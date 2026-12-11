from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

import discord
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import (
    INFINITE_RANK_SCORE,
    CoupleData,
    DailyQuestProgress,
    UserEconomy,
    UserZooData,
)
from bot.economy.config import ECON, total_xp_for_level, vn_day_bounds
from bot.economy.engine import (
    ensure_daily_quests,
    format_mooncoin_balance,
    maybe_claim_checklist,
)
from bot.services.accounts import card
from bot.ui.v2_factory import ComponentV2Factory, render_progress_bar
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

METRICS = {
    "mooncoin": "wallet",
    "level": "xp",
    "zoo": "zoo_points",
    "streak": "daily_streak",
    "cookie": "cookies_received",
    "couples": "love_points",
}


class RankPicker(discord.ui.Select[Any]):
    def __init__(self, cog: Progression, ctx: commands.Context[Any], lang: str) -> None:
        super().__init__(
            options=[
                discord.SelectOption(label=t(lang, "owo.rank." + key), value=key)
                for key in METRICS
            ]
        )
        self.cog, self.ctx, self.lang = cog, ctx, lang

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await ComponentV2Factory.edit_v2(
            interaction, await self.cog.board(self.ctx, self.values[0], self.lang)
        )


class Progression(MoonCog):
    async def _load_daily_progress(
        self, ctx: commands.Context[Any]
    ) -> tuple[UserEconomy, DailyQuestProgress, int, int, str]:
        guild_id = guild_of(ctx).id
        uid = ctx.author.id
        now = float(self.bot.ledger.clock())
        _, reset_ts = vn_day_bounds(now)
        rng = self.bot.ledger.random

        async def sync_progress(
            tx: Transaction,
        ) -> tuple[UserEconomy, DailyQuestProgress, int]:
            user = await tx.get(UserEconomy, guild_id, uid)
            progress = await tx.get(DailyQuestProgress, guild_id, uid)
            ensure_daily_quests(user, progress, now)
            bonus = await maybe_claim_checklist(
                tx, user, progress, now=now, rng=rng
            )
            await tx.put(progress)
            await tx.put(user)
            return user, progress, bonus

        user, progress, bonus = await self.bot.db.mutate(
            guild_id, (uid,), sync_progress
        )
        lang = await guild_lang(self.bot, guild_id)
        return user, progress, bonus, reset_ts, lang

    @hybrid("ECONOMY", aliases=["dailyquest"], with_app_command=False)
    async def quest(self, ctx: commands.Context) -> None:
        """Xem ba nhiệm vụ hằng ngày (UTC+7) và tiến độ nhận thưởng."""
        _, progress, _, reset, lang = await self._load_daily_progress(ctx)
        lines: list[str] = []
        for task in progress.tasks:
            key = str(task.get("key", "hunt"))
            cur = int(task.get("progress", 0))
            target = int(task.get("target", 1))
            claimed = bool(task.get("claimed", False))
            coins = int(task.get("reward_coins", 0))
            xp = int(task.get("reward_xp", 0))
            crates = int(task.get("reward_crates", 0))
            crate_txt = f" + 🧰×{crates}" if crates > 0 else ""
            lines.append(
                f"{'✅' if claimed else '⬜'} {t(lang, 'owo.task.' + key)} · "
                f"{render_progress_bar(cur, target, width=8)} {min(cur, target)}/{target} "
                f"(`+{coins:,} MC, +{xp} XP{crate_txt}`)"
            )
        lines.append(f"🕛 <t:{reset}:R>")
        await card(ctx, "owo.quest", "\n".join(lines))

    @hybrid("ECONOMY", aliases=["cl"], with_app_command=False)
    async def checklist(self, ctx: commands.Context) -> None:
        """Xem checklist hằng ngày (+1.000 MoonCoin & 1 hộp khi hoàn tất đủ 5 mục)."""
        _, progress, bonus, reset, lang = await self._load_daily_progress(ctx)
        lines: list[str] = []
        for key in ("daily", "say", "hunt", "cookie", "quest"):
            done = bool(progress.checklist_flags.get(key, False))
            lines.append(f"{'✅' if done else '⬜'} {t(lang, 'owo.task.' + key)}")
        reward_status = (
            t(
                lang,
                "owo.checklist_claimed",
                coins=ECON.CHECKLIST_REWARD_COINS,
            )
            if progress.checklist_claimed
            else t(
                lang,
                "owo.checklist_reward_hint",
                coins=ECON.CHECKLIST_REWARD_COINS,
            )
        )
        if bonus > 0:
            lines.append(f"🎉 **+{bonus:,} MC** + 🎁 ×1")
        lines.append(reward_status)
        lines.append(f"🕛 <t:{reset}:R>")
        await card(ctx, "owo.checklist", "\n".join(lines))

    async def ranks(self, guild: int, key: str) -> list[tuple[int, int]]:
        model = (
            UserZooData
            if key == "zoo"
            else CoupleData
            if key == "couples"
            else UserEconomy
        )
        docs = await self.bot.db.ranked(model, guild, None)
        scored: list[tuple[int, int]] = []
        for row in docs:
            uid = int(row["id"])
            if key == "mooncoin":
                if bool(row.get("infinite_balance")):
                    val = INFINITE_RANK_SCORE
                else:
                    val = int(row.get("wallet", row.get("balance", 0)) or 0) + int(
                        row.get("bank") or 0
                    )
            elif key == "level":
                if bool(row.get("infinite_exp")):
                    val = INFINITE_RANK_SCORE
                else:
                    val = total_xp_for_level(int(row.get("level") or 1)) + int(
                        row.get("xp") or 0
                    )
            elif key == "streak":
                val = int(row.get("daily_streak") or row.get("streak") or 0)
            elif key == "cookie":
                val = int(row.get("cookies_received") or row.get("cookies") or 0)
            else:
                val = int(row.get(METRICS[key]) or 0)
            scored.append((uid, val))
        return sorted(scored, key=lambda entry: (-entry[1], entry[0]))

    async def board(
        self, ctx: commands.Context[Any], key: str, lang: str
    ) -> Any:
        rows = await self.ranks(guild_of(ctx).id, key)
        if key == "couples":
            from bot.services.ledger import ring_display_name

            couples_meta = {
                row["id"]: (row.get("partners", []), row.get("ring"))
                for row in await self.bot.db.ranked(
                    CoupleData, guild_of(ctx).id, None
                )
            }
            lines = []
            for i, (pair, value) in enumerate(rows[:10], 1):
                partner_ids, ring_id = couples_meta.get(pair, ([], None))
                who = " 💞 ".join(f"<@{uid}>" for uid in partner_ids)
                ring_suffix = f" · {ring_display_name(ring_id, lang)}" if ring_id else ""
                lines.append(f"**{i}.** {who} · {value:,}{ring_suffix}")
        else:
            lines = [
                f"**{i}.** <@{uid}> · "
                + (
                    format_mooncoin_balance(0, True)
                    if (key == "mooncoin" and value >= INFINITE_RANK_SCORE)
                    else "Lv. ∞ • ∞ EXP"
                    if (key == "level" and value >= INFINITE_RANK_SCORE)
                    else f"{value:,}"
                )
                for i, (uid, value) in enumerate(rows[:10], 1)
            ]
        return ComponentV2Factory.build_card(
            title=t(lang, "owo.rank." + key),
            sections=lines or ["∅"],
            action_rows=[discord.ui.ActionRow(RankPicker(self, ctx, lang))],
            author_id=ctx.author.id,
            timeout=90,
            lang=lang,
        )

    @hybrid("ECONOMY", with_app_command=False)
    async def top(
        self,
        ctx: commands.Context,
        category: Literal[
            "mooncoin", "level", "zoo", "streak", "cookie", "couples"
        ] = "mooncoin",
    ) -> None:
        """Chọn bảng xếp hạng của máy chủ."""
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        await ComponentV2Factory.send_v2(
            ctx,
            await self.board(ctx, category, lang),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid("ECONOMY", with_app_command=False)
    async def my(self, ctx: commands.Context) -> None:
        """Xem thứ hạng cá nhân theo từng hạng mục."""
        guild = guild_of(ctx).id
        lang = await guild_lang(self.bot, guild)
        lines: list[str] = []
        for key in METRICS:
            rows = await self.ranks(guild, key)
            if key == "couples":
                pairs = await self.bot.db.ranked(CoupleData, guild, None)
                ids = {
                    row["id"]
                    for row in pairs
                    if ctx.author.id in row.get("partners", [])
                }
            else:
                ids = {ctx.author.id}
            rank = next(
                (str(i) for i, (uid, _) in enumerate(rows, 1) if uid in ids),
                "—",
            )
            lines.append(f"{t(lang, 'owo.rank.' + key)} · #{rank}")
        view = ComponentV2Factory.build_card(
            title=t(lang, "owo.my"),
            sections=["\n".join(lines)],
            action_rows=[discord.ui.ActionRow(RankPicker(self, ctx, lang))],
            author_id=ctx.author.id,
            timeout=90,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx, view, allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Progression(bot))
