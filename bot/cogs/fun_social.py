from __future__ import annotations

import hashlib
import re

import discord
from discord.ext import commands

from bot.database.models import UserEconomy
from bot.services.accounts import accounts, card
from bot.services.progression import period, record_event, refresh
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t


class FunSocial(MoonCog):
    async def social_reward(self, ctx, target, kind):
        guild = guild_of(ctx).id
        if target.bot or (kind in {"cookie", "curse"} and target.id == ctx.author.id):
            raise Problem.from_key("economy.err.choose_other")
        now = int(self.bot.ledger.clock())

        def update(sender: UserEconomy, receiver: UserEconomy):
            refresh(sender, now)
            action = "cookie" if kind == "cookie" else "luck"
            if action == "cookie":
                if sender.activity.get("cookie"):
                    raise Problem.from_key("owo.wait", ready=period(now)[1])
                receiver.cookies += 1
                result = f"🍪 ×{receiver.cookies}"
            else:
                ready = sender.timers.get("luck", -43200) + 43200
                if now < ready:
                    raise Problem.from_key("owo.wait", ready=ready)
                sender.timers["luck"] = now
                receiver.luck_points = max(
                    0, receiver.luck_points + (1 if kind == "pray" else -1)
                )
                sender.balance += 10
                result = f"🍀 {receiver.luck_points} · +10 MC"
            record_event(sender, action, now)
            return result

        value = await accounts(self.bot.db, guild, (ctx.author.id, target.id), update)
        await card(
            ctx,
            "owo.task." + ("cookie" if kind == "cookie" else "luck"),
            f"{ctx.author.mention} → {target.mention} · {value}",
        )

    @hybrid("ECONOMY")
    async def cookie(self, ctx: commands.Context, user: discord.Member):
        """Tặng một chiếc bánh mỗi ngày."""
        await self.social_reward(ctx, user, "cookie")

    @hybrid("ECONOMY")
    async def pray(self, ctx: commands.Context, user: discord.Member | None = None):
        """Cầu may cho một thành viên."""
        await self.social_reward(ctx, user or ctx.author, "pray")

    @hybrid("ECONOMY")
    async def curse(self, ctx: commands.Context, user: discord.Member):
        """Giảm một điểm may mắn của người chơi."""
        await self.social_reward(ctx, user, "curse")

    async def show_profile(self, ctx, user):
        economy = self.bot.get_cog("Economy")
        await economy.bal.callback(economy, ctx, user)

    @hybrid("ECONOMY")
    async def profile(self, ctx: commands.Context, user: discord.Member | None = None):
        """Xem hồ sơ, số dư và hạn mức trong ngày."""
        await self.show_profile(ctx, user)

    @hybrid("ECONOMY")
    async def level(self, ctx: commands.Context, user: discord.Member | None = None):
        """Xem cấp và tiến độ EXP."""
        await self.show_profile(ctx, user)


class FunTools(commands.GroupCog, group_name="fun"):
    """Trò vui và tiện ích."""

    def __init__(self, bot):
        self.bot = bot

    @hybrid()
    async def ship(
        self,
        ctx: commands.Context,
        user1: discord.Member,
        user2: discord.Member | None = None,
    ):
        """Xem độ hợp nhau của hai thành viên."""
        other = user2 or ctx.author
        pair = sorted([user1.id, other.id])
        score = int.from_bytes(hashlib.sha256(str(pair).encode()).digest()[:4]) % 101
        await card(ctx, "owo.social", f"{user1.mention} 💗 {other.mention} · {score}%")

    @hybrid()
    async def owoify(self, ctx: commands.Context, *, text: str):
        """Đổi câu thành giọng OwO."""
        await card(ctx, "OwO", re.sub("[rl]", "w", text, flags=re.IGNORECASE) + " OwO")

    @hybrid()
    async def avatar(self, ctx: commands.Context, user: discord.Member | None = None):
        """Xem ảnh đại diện."""
        who = user or ctx.author
        await card(ctx, who.display_name, "", banner_url=who.display_avatar.url)

    @hybrid(name="8b")
    async def eight_ball(self, ctx: commands.Context, *, question: str):
        """Hỏi quả cầu số tám."""
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        answer = self.bot.ledger.random.choice(["yes", "no", "later"])
        await card(ctx, "🎱", f"{question[:500]}\n{t(lang, 'owo.' + answer)}")

    @hybrid()
    async def roll(
        self, ctx: commands.Context, sides: commands.Range[int, 2, 1_000_000] = 6
    ):
        """Tung xúc xắc."""
        await card(
            ctx, "🎲", f"{self.bot.ledger.random.randint(1, sides):,} / {sides:,}"
        )

    @hybrid()
    async def choose(self, ctx: commands.Context, *, options: str):
        """Chọn giữa các phương án phân cách bằng dấu phẩy hoặc |."""
        choices = [s.strip() for s in re.split(r"[|,]", options) if s.strip()]
        if len(choices) < 2:
            raise Problem.from_key("owo.options")
        await card(ctx, "🎯", self.bot.ledger.random.choice(choices))


async def setup(bot):
    await bot.add_cog(FunSocial(bot))
    await bot.add_cog(FunTools(bot))
