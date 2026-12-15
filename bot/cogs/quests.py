from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiosqlite
import discord
from discord.ext import commands, tasks
from pymongo.errors import PyMongoError

from bot.database.adapter import Transaction
from bot.database.models import UserEconomy, UserLevelData, UserQuestTracker
from bot.economy.config import vn_day_bounds
from bot.economy.engine import add_wallet_cash, apply_xp_gain, is_bot_command_text
from bot.services.leveling import gain_xp
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    render_progress_bar,
    user_avatar_url,
)
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.security_helpers import Locks

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

_QUEST_SYNC_ERRORS = (
    OSError,
    TimeoutError,
    RuntimeError,
    ValueError,
    discord.HTTPException,
    aiosqlite.Error,
    PyMongoError,
)


@dataclass(frozen=True, slots=True)
class DailyObjectiveSpec:
    obj_id: str
    target: int
    reward_coins: int
    reward_xp: int


DAILY_OBJECTIVE_SPECS: tuple[DailyObjectiveSpec, ...] = (
    DailyObjectiveSpec("chat_15", target=15, reward_coins=600, reward_xp=80),
    DailyObjectiveSpec("voice_or_work", target=10, reward_coins=750, reward_xp=100),
    DailyObjectiveSpec("snowball_or_daily", target=2, reward_coins=650, reward_xp=90),
)
SPEC_BY_ID: dict[str, DailyObjectiveSpec] = {
    spec.obj_id: spec for spec in DAILY_OBJECTIVE_SPECS
}


def build_fresh_objectives() -> list[dict[str, Any]]:
    return [
        {
            "id": spec.obj_id,
            "progress": 0,
            "target": spec.target,
            "reward_coins": spec.reward_coins,
            "reward_xp": spec.reward_xp,
            "claimed": False,
        }
        for spec in DAILY_OBJECTIVE_SPECS
    ]


def ensure_tracker_for_day(tracker: UserQuestTracker, day_vn: str) -> bool:
    if tracker.day_vn == day_vn and len(tracker.objectives) == len(
        DAILY_OBJECTIVE_SPECS
    ):
        return False
    tracker.day_vn = day_vn
    tracker.objectives = build_fresh_objectives()
    tracker.last_voice_bucket = -1
    return True


class _ClaimQuestsButton(discord.ui.Button["QuestsView"]):
    def __init__(self, label: str, *, disabled: bool) -> None:
        super().__init__(
            label=label[:80],
            style=discord.ButtonStyle.success,
            disabled=disabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_claim(interaction)


class QuestsView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Quests,
        guild: discord.Guild,
        member: discord.abc.User,
        tracker: UserQuestTracker,
        reset_ts: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
        claim_banner: str | None = None,
    ) -> None:
        super().__init__(author_id=member.id, lang=lang, timeout=180.0)
        self.cog = cog
        self.guild = guild
        self.member = member
        self.tracker = tracker
        self.reset_ts = reset_ts
        self.claim_banner = claim_banner
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.author_id:
            return True
        card = ComponentV2Factory.build_card(
            title=t(self.lang, "errors.action_unavailable"),
            sections=[t(self.lang, "v2.err.owner_only")],
            accent_color=V2Palette.WARNING,
            lang=self.lang,
        )
        await interaction.response.send_message(
            view=card,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        claimable_count = 0
        completed_all = True
        obj_lines: list[str] = []

        for item in self.tracker.objectives:
            oid = str(item.get("id", "chat_15"))
            cur = max(0, int(item.get("progress", 0)))
            target = max(1, int(item.get("target", 1)))
            coins = max(0, int(item.get("reward_coins", 0)))
            xp = max(0, int(item.get("reward_xp", 0)))
            claimed = bool(item.get("claimed", False))
            done = cur >= target
            if not done:
                completed_all = False
            if done and not claimed:
                claimable_count += 1
                badge = "🎁"
                state_txt = t(self.lang, "quests.state.ready")
            elif claimed:
                badge = "✅"
                state_txt = t(self.lang, "quests.state.claimed")
            else:
                badge = "⏳"
                state_txt = f"{min(cur, target)}/{target}"

            bar = render_progress_bar(min(cur, target), target, width=10)
            desc = t(self.lang, f"quests.obj.{oid}")
            obj_lines.append(
                f"{badge} **{desc}** — `{state_txt}`\n"
                f"{bar} · 🪙 **+{coins:,} MC** · ✨ **+{xp:,} XP**"
            )

        sections = [
            "\n\n".join(obj_lines),
            t(self.lang, "quests.reset_line", reset=self.reset_ts),
        ]
        if self.claim_banner:
            sections.append(self.claim_banner)

        rows = [
            discord.ui.ActionRow(
                _ClaimQuestsButton(
                    t(self.lang, "quests.btn_claim"),
                    disabled=claimable_count <= 0,
                )
            )
        ]
        accent = (
            V2Palette.SUCCESS
            if completed_all and claimable_count == 0
            else V2Palette.BRAND
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "quests.title"),
                subtitle=t(
                    self.lang,
                    "quests.subtitle",
                    user=discord.utils.escape_mentions(self.member.display_name),
                ),
                sections=sections,
                thumbnail_url=user_avatar_url(self.member),
                action_rows=rows,
                accent_color=accent,
                footer_text=t(self.lang, "quests.footer"),
                brand=self.guild.name,
            )
        )

    async def handle_claim(self, interaction: discord.Interaction) -> None:
        claimed_count, coins, xp, updated, reset_ts = (
            await self.cog.claim_ready_objectives(self.guild.id, interaction.user.id)
        )
        if claimed_count <= 0:
            notice = ComponentV2Factory.build_card(
                title=t(self.lang, "quests.title"),
                sections=[t(self.lang, "quests.err_nothing_to_claim")],
                accent_color=V2Palette.WARNING,
                lang=self.lang,
            )
            await interaction.response.send_message(
                view=notice,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer()
        self.tracker = updated
        self.reset_ts = reset_ts
        self.claim_banner = t(
            self.lang,
            "quests.claimed_banner",
            count=claimed_count,
            coins=f"{coins:,}",
            xp=f"{xp:,}",
        )
        kitchen_cog = self.cog.bot.get_cog("TetKitchen")
        if kitchen_cog is not None and hasattr(
            kitchen_cog, "maybe_drop_activity_ingredient"
        ):
            dropped = await kitchen_cog.maybe_drop_activity_ingredient(
                self.guild.id, interaction.user.id
            )
            if dropped:
                from bot.ui.tet_kitchen_v2 import ingredient_label

                self.claim_banner += "\n" + t(
                    self.lang,
                    "tet.kitchen.activity_drop_line",
                    item=ingredient_label(dropped, self.lang),
                )
        self._rebuild()
        await interaction.edit_original_response(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class Quests(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self.clock = time.time
        self._user_locks = Locks()
        self._chat_done_day: dict[tuple[int, int], str] = {}

    async def cog_load(self) -> None:
        self.voice_quest_tick.start()

    async def cog_unload(self) -> None:
        self.voice_quest_tick.cancel()

    async def get_synced_tracker(
        self, guild_id: int, user_id: int
    ) -> tuple[UserQuestTracker, int]:
        now = float(self.clock())
        day_vn, reset_ts = vn_day_bounds(now)
        async with self._user_locks.for_key((guild_id, user_id)):

            async def _sync(tx: Transaction) -> UserQuestTracker:
                tracker = await tx.get(UserQuestTracker, guild_id, user_id)
                if ensure_tracker_for_day(tracker, day_vn):
                    await tx.put(tracker)
                return tracker

            tracker = await self.bot.db.mutate(guild_id, (user_id,), _sync)
        return tracker, reset_ts

    async def increment_objective(
        self,
        guild_id: int,
        user_id: int,
        obj_id: str,
        delta: int = 1,
        *,
        voice_minute_bucket: int | None = None,
    ) -> UserQuestTracker:
        step = max(1, int(delta))
        now = float(self.clock())
        day_vn, _ = vn_day_bounds(now)
        async with self._user_locks.for_key((guild_id, user_id)):

            async def _inc(tx: Transaction) -> UserQuestTracker:
                tracker = await tx.get(UserQuestTracker, guild_id, user_id)
                changed = ensure_tracker_for_day(tracker, day_vn)
                if voice_minute_bucket is not None:
                    if tracker.last_voice_bucket >= voice_minute_bucket:
                        if changed:
                            await tx.put(tracker)
                        return tracker
                    tracker.last_voice_bucket = voice_minute_bucket
                    changed = True

                for item in tracker.objectives:
                    if item.get("id") != obj_id:
                        continue
                    cur = max(0, int(item.get("progress", 0)))
                    target = max(1, int(item.get("target", 1)))
                    if cur < target:
                        item["progress"] = min(target, cur + step)
                        changed = True
                    if obj_id == "chat_15" and int(item.get("progress", 0)) >= target:
                        if len(self._chat_done_day) > 5000:
                            self._chat_done_day.clear()
                        self._chat_done_day[(guild_id, user_id)] = day_vn
                    break

                if changed:
                    await tx.put(tracker)
                return tracker

            return await self.bot.db.mutate(guild_id, (user_id,), _inc)

    async def claim_ready_objectives(
        self, guild_id: int, user_id: int
    ) -> tuple[int, int, int, UserQuestTracker, int]:
        now = float(self.clock())
        day_vn, reset_ts = vn_day_bounds(now)
        events_cog = self.bot.get_cog("TetEvents")
        quest_multiplier = 1
        if events_cog is not None and hasattr(events_cog, "get_tet_quest_multiplier"):
            quest_multiplier = await events_cog.get_tet_quest_multiplier(
                guild_id, user_id
            )
        async with self._user_locks.for_key((guild_id, user_id)):

            async def _claim(
                tx: Transaction,
            ) -> tuple[int, int, int, UserQuestTracker]:
                tracker = await tx.get(UserQuestTracker, guild_id, user_id)
                ensure_tracker_for_day(tracker, day_vn)
                claimed_count = 0
                total_coins = 0
                total_xp = 0
                for item in tracker.objectives:
                    cur = max(0, int(item.get("progress", 0)))
                    target = max(1, int(item.get("target", 1)))
                    if cur >= target and not bool(item.get("claimed", False)):
                        item["claimed"] = True
                        claimed_count += 1
                        total_coins += max(0, int(item.get("reward_coins", 0))) * quest_multiplier
                        total_xp += max(0, int(item.get("reward_xp", 0))) * quest_multiplier

                if claimed_count <= 0:
                    await tx.put(tracker)
                    return 0, 0, 0, tracker

                wallet = await tx.get(UserEconomy, guild_id, user_id)
                if total_coins > 0:
                    add_wallet_cash(wallet, total_coins)
                    await tx.log_economy_ledger(
                        guild_id,
                        user_id,
                        delta=total_coins,
                        account="wallet",
                        reason="daily_quests_v2",
                        balance_after=wallet.wallet,
                        ts=now,
                    )
                if total_xp > 0:
                    await apply_xp_gain(
                        tx,
                        wallet,
                        total_xp,
                        now=now,
                        clamp_daily=False,
                        preserve_first_chat=True,
                    )
                    lvl_data = await tx.get(UserLevelData, guild_id, user_id)
                    gain_xp(lvl_data, total_xp)
                    await tx.put(lvl_data)

                await tx.put(wallet)
                await tx.put(tracker)
                return claimed_count, total_coins, total_xp, tracker

            count, coins, xp, updated = await self.bot.db.mutate(
                guild_id, (user_id,), _claim
            )
        return count, coins, xp, updated, reset_ts

    def _map_command_to_quest(self, qualified_name: str) -> tuple[str, int] | None:
        qname = qualified_name.strip().lower()
        if qname == "work":
            return "voice_or_work", 5
        if qname in ("snowball", "winter snowball"):
            return "snowball_or_daily", 1
        if qname in ("daily", "giftbox", "winter giftbox"):
            return "snowball_or_daily", 2
        return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        if is_bot_command_text(message.content, prefix=self.bot.settings.prefix):
            return
        now = float(self.clock())
        day_vn, _ = vn_day_bounds(now)
        key = (message.guild.id, message.author.id)
        if self._chat_done_day.get(key) == day_vn:
            return
        try:
            await self.increment_objective(
                message.guild.id, message.author.id, "chat_15", 1
            )
        except _QUEST_SYNC_ERRORS:
            log.debug("Không thể cập nhật tiến độ quest chat cho %s", message.author.id)

    @commands.Cog.listener()
    async def on_command_completion(self, ctx: commands.Context[Any]) -> None:
        if ctx.guild is None or ctx.author.bot or ctx.command is None:
            return
        mapped = self._map_command_to_quest(ctx.command.qualified_name)
        if mapped is None:
            return
        try:
            await self.increment_objective(
                ctx.guild.id, ctx.author.id, mapped[0], mapped[1]
            )
        except _QUEST_SYNC_ERRORS:
            log.debug("Không thể cập nhật tiến độ quest command cho %s", ctx.author.id)

    @commands.Cog.listener()
    async def on_app_command_completion(
        self,
        interaction: discord.Interaction,
        command: discord.app_commands.Command[Any, ..., Any]
        | discord.app_commands.ContextMenu,
    ) -> None:
        if (
            interaction.guild is None
            or interaction.user.bot
            or isinstance(command, commands.hybrid.HybridAppCommand)
        ):
            return
        qname = getattr(command, "qualified_name", "")
        mapped = self._map_command_to_quest(str(qname))
        if mapped is None:
            return
        try:
            await self.increment_objective(
                interaction.guild.id, interaction.user.id, mapped[0], mapped[1]
            )
        except _QUEST_SYNC_ERRORS:
            log.debug(
                "Không thể cập nhật tiến độ quest slash cho %s", interaction.user.id
            )

    @tasks.loop(minutes=1)
    async def voice_quest_tick(self) -> None:
        now = float(self.clock())
        bucket = int(now // 60)
        for guild in self.bot.guilds:
            for vc in guild.voice_channels:
                humans = [
                    m
                    for m in vc.members
                    if not m.bot
                    and m.voice is not None
                    and not m.voice.self_deaf
                    and not m.voice.deaf
                ]
                for member in humans:
                    try:
                        await self.increment_objective(
                            guild.id,
                            member.id,
                            "voice_or_work",
                            1,
                            voice_minute_bucket=bucket,
                        )
                    except _QUEST_SYNC_ERRORS:
                        log.debug(
                            "Không thể cập nhật tiến độ voice quest cho %s", member.id
                        )

    @voice_quest_tick.before_loop
    async def before_voice_quest_tick(self) -> None:
        await self.bot.wait_until_ready()

    @hybrid("ECONOMY", name="quests", aliases=["nhiemvu", "nv"], with_app_command=False)
    async def quests(self, ctx: commands.Context[Any]) -> None:
        """Theo dõi 3 nhiệm vụ hằng ngày (reset 00:00 UTC+7) và nhận thưởng MoonCoin + XP."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        tracker, reset_ts = await self.get_synced_tracker(guild.id, ctx.author.id)
        view = QuestsView(
            self, guild, ctx.author, tracker, reset_ts, lang=lang
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Quests(bot))
