from __future__ import annotations

from typing import Literal

import discord
from discord.ext import commands

from bot.database.models import CoupleData, UserEconomy, UserZooData
from bot.services.accounts import card
from bot.services.progression import QUESTS, period, refresh
from bot.ui.v2_factory import ComponentV2Factory, render_progress_bar
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.i18n import guild_lang, t

METRICS = {
    "mooncoin": "balance",
    "level": "xp",
    "zoo": "zoo_points",
    "streak": "streak",
    "cookie": "cookies",
    "couples": "love_points",
}


class RankPicker(discord.ui.Select):
    def __init__(self, cog, ctx, lang):
        super().__init__(
            options=[
                discord.SelectOption(label=t(lang, "owo.rank." + key), value=key)
                for key in METRICS
            ]
        )
        self.cog, self.ctx, self.lang = cog, ctx, lang

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await ComponentV2Factory.edit_v2(
            interaction, await self.cog.board(self.ctx, self.values[0], self.lang)
        )


class Progression(MoonCog):
    async def daily_state(self, ctx):
        user = await self.bot.db.get(UserEconomy, guild_of(ctx).id, ctx.author.id)
        now = self.bot.ledger.clock()
        refresh(user, now)
        return user, period(now)[1], await guild_lang(self.bot, guild_of(ctx).id)

    @hybrid("ECONOMY", aliases=["q"], with_app_command=False)
    async def quest(self, ctx: commands.Context):
        """Xem ba nhiệm vụ hôm nay và tiến độ nhận thưởng."""
        user, reset, lang = await self.daily_state(ctx)
        lines = [
            f"{'✅' if key in user.quest_claims else '⬜'} {t(lang, 'owo.task.' + key)} · {render_progress_bar(user.activity.get(key, 0), QUESTS[key], width=8)} {min(user.activity.get(key, 0), QUESTS[key])}/{QUESTS[key]}"
            for key in user.quests
        ]
        await card(
            ctx, "owo.quest", "\n".join([*lines, f"🎁 120 MC + 30 EXP · <t:{reset}:R>"])
        )

    @hybrid("ECONOMY", aliases=["cl"], with_app_command=False)
    async def checklist(self, ctx: commands.Context):
        """Xem các hoạt động còn lại trong ngày."""
        user, reset, lang = await self.daily_state(ctx)
        lines = []
        for key in ("daily", "quest", "cookie", "luck", "work"):
            done = (
                len(user.quest_claims) == 3
                if key == "quest"
                else user.activity.get(key, 0)
            )
            lines.append(f"{'✅' if done else '⬜'} {t(lang, 'owo.task.' + key)}")
        await card(ctx, "owo.checklist", "\n".join([*lines, f"🕛 <t:{reset}:R>"]))

    async def ranks(self, guild, key):
        model = UserZooData if key == "zoo" else CoupleData if key == "couples" else UserEconomy
        docs = await self.bot.db.ranked(model, guild, None)
        field = METRICS[key]
        return sorted(
            (
                (
                    row["id"],
                    row.get(field, 0)
                    + (row.get("bank", 0) if key == "mooncoin" else 0),
                )
                for row in docs
            ),
            key=lambda entry: (-entry[1], entry[0]),
        )

    async def board(self, ctx, key, lang):
        rows = await self.ranks(guild_of(ctx).id, key)
        if key == "couples":
            couples = {row["id"]: row.get("partners", []) for row in await self.bot.db.ranked(CoupleData, guild_of(ctx).id, None)}
            lines = [f"**{i}.** {' 💞 '.join(f'<@{uid}>' for uid in couples.get(pair, []))} · {value:,}" for i, (pair, value) in enumerate(rows[:10], 1)]
        else:
            lines = [f"**{i}.** <@{uid}> · {value:,}" for i, (uid, value) in enumerate(rows[:10], 1)]
        return ComponentV2Factory.build_card(
            title=t(lang, "owo.rank." + key),
            sections=lines or ["∅"],
            action_rows=[discord.ui.ActionRow(RankPicker(self, ctx, lang))],
            author_id=ctx.author.id,
            timeout=90,
            lang=lang,
        )

    @hybrid("ECONOMY")
    async def top(
        self,
        ctx: commands.Context,
        category: Literal["mooncoin", "level", "zoo", "streak", "cookie", "couples"] = "mooncoin",
    ):
        """Chọn bảng xếp hạng của máy chủ."""
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        await ComponentV2Factory.send_v2(ctx, await self.board(ctx, category, lang), allowed_mentions=discord.AllowedMentions.none())

    @hybrid("ECONOMY", with_app_command=False)
    async def my(self, ctx: commands.Context):
        """Xem thứ hạng cá nhân theo từng hạng mục."""
        guild = guild_of(ctx).id
        lang = await guild_lang(self.bot, guild)
        lines = []
        for key in METRICS:
            rows = await self.ranks(guild, key)
            if key == "couples":
                pairs = await self.bot.db.ranked(CoupleData, guild, None)
                ids = {row["id"] for row in pairs if ctx.author.id in row.get("partners", [])}
            else:
                ids = {ctx.author.id}
            rank = next(
                (str(i) for i, (uid, _) in enumerate(rows, 1) if uid in ids),
                "—",
            )
            lines.append(f"{t(lang, 'owo.rank.' + key)} · #{rank}")
        view = ComponentV2Factory.build_card(title=t(lang, "owo.my"), sections=["\n".join(lines)],
            action_rows=[discord.ui.ActionRow(RankPicker(self, ctx, lang))], author_id=ctx.author.id, timeout=90, lang=lang)
        await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Progression(bot))
