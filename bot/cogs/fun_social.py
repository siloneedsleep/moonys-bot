from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import DailyQuestProgress, UserEconomy
from bot.economy.config import ECON, vn_day_bounds
from bot.economy.engine import record_daily_action
from bot.services.accounts import card
from bot.utils.checks import MoonCog, command_guard, guild_of, hybrid
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


class FunSocial(MoonCog):
    async def social_reward(
        self,
        ctx: commands.Context[Any],
        target: discord.Member,
        kind: Literal["cookie", "pray", "curse"],
    ) -> None:
        guild = guild_of(ctx).id
        if target.bot or (kind in {"cookie", "curse"} and target.id == ctx.author.id):
            raise Problem.from_key("economy.err.choose_other")
        now = float(self.bot.ledger.clock())
        today_vn, next_midnight = vn_day_bounds(now)
        rng = self.bot.ledger.random

        async def update(tx: Transaction) -> str:
            sender = await tx.get(UserEconomy, guild, ctx.author.id)
            receiver = (
                sender
                if target.id == ctx.author.id
                else await tx.get(UserEconomy, guild, target.id)
            )
            progress = await tx.get(DailyQuestProgress, guild, ctx.author.id)

            if kind == "cookie":
                if sender.cookie_sent_day_vn == today_vn:
                    raise Problem.from_key("owo.wait", ready=next_midnight)
                sender.cookie_sent_day_vn = today_vn
                receiver.cookies_received += 1
                receiver.cookies = receiver.cookies_received
                await record_daily_action(
                    tx, sender, progress, "cookie", amount=1, now=now, rng=rng
                )
                result = f"🍪 ×{receiver.cookies_received:,}"
            else:
                cd = ECON.PRAY_CURSE_COOLDOWN_SECONDS
                ready = sender.timers.get("luck", -cd) + cd
                if int(now) < ready:
                    raise Problem.from_key("owo.wait", ready=ready)
                sender.timers["luck"] = int(now)
                receiver.luck_points = max(
                    0, receiver.luck_points + (1 if kind == "pray" else -1)
                )
                result = f"🍀 {receiver.luck_points:,}"

            await tx.put(progress)
            await tx.put(sender)
            if receiver is not sender:
                await tx.put(receiver)
            return result

        value = await self.bot.db.mutate(guild, (ctx.author.id, target.id), update)
        await card(
            ctx,
            "owo.task." + ("cookie" if kind == "cookie" else "luck"),
            f"{ctx.author.mention} → {target.mention} · {value}",
        )

    @hybrid("ECONOMY")
    async def cookie(self, ctx: commands.Context, user: discord.Member) -> None:
        """Tặng một chiếc bánh may mắn mỗi ngày (reset 00:00 UTC+7)."""
        await self.social_reward(ctx, user, "cookie")

    @hybrid("ECONOMY", with_app_command=False)
    async def pray(
        self, ctx: commands.Context, user: discord.Member | None = None
    ) -> None:
        """Cầu may tăng luck_points (cooldown 5 phút)."""
        await self.social_reward(ctx, user or member_target(ctx), "pray")

    @hybrid("ECONOMY", with_app_command=False)
    async def curse(self, ctx: commands.Context, user: discord.Member) -> None:
        """Giảm một điểm may mắn của người chơi (cooldown 5 phút)."""
        await self.social_reward(ctx, user, "curse")

    async def show_profile(
        self, ctx: commands.Context[Any], user: discord.Member | None
    ) -> None:
        economy: Any = self.bot.get_cog("Economy")
        await economy.bal.callback(economy, ctx, user)

    @hybrid("ECONOMY", with_app_command=False)
    async def profile(
        self, ctx: commands.Context, user: discord.Member | None = None
    ) -> None:
        """Xem hồ sơ, số dư và hạn mức trong ngày."""
        await self.show_profile(ctx, user)


def member_target(ctx: commands.Context[Any]) -> discord.Member:
    if isinstance(ctx.author, discord.Member):
        return ctx.author
    raise Problem.from_key("checks.guild_only")


@app_commands.guild_only()
class FunTools(commands.GroupCog, group_name="fun"):
    """Trò vui và tiện ích."""

    def __init__(self, bot: Moonys) -> None:
        self.bot = bot

    async def invoke_fun(
        self, interaction: discord.Interaction, name: str, **kwargs: Any
    ) -> None:
        ctx = await self.bot.get_context(interaction)
        command: Any = self.bot.get_command(name)
        if command is not None:
            ctx.command = command
            if await command_guard(ctx) and await command.can_run(ctx):
                await ctx.invoke(command, **kwargs)

    @app_commands.command(
        name="leaderboard",
        description="Xem bảng xếp hạng MoonCoin và cặp đôi.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def leaderboard_slash(self, interaction: discord.Interaction) -> None:
        await self.invoke_fun(interaction, "leaderboard")

    @app_commands.command(
        name="quest",
        description="Xem ba nhiệm vụ trong ngày (UTC+7).",
        extras={"category": "ECONOMY"},
    )
    async def quest_slash(self, interaction: discord.Interaction) -> None:
        await self.invoke_fun(interaction, "quest")

    @app_commands.command(
        name="checklist",
        description="Xem checklist hoạt động hằng ngày.",
        extras={"category": "ECONOMY"},
    )
    async def checklist_slash(self, interaction: discord.Interaction) -> None:
        await self.invoke_fun(interaction, "checklist")

    @app_commands.command(
        name="my",
        description="Xem thứ hạng cá nhân.",
        extras={"category": "ECONOMY"},
    )
    async def my_slash(self, interaction: discord.Interaction) -> None:
        await self.invoke_fun(interaction, "my")

    @app_commands.command(
        name="pray",
        description="Cầu may cho một thành viên (cooldown 5 phút).",
        extras={"category": "ECONOMY"},
    )
    async def pray_slash(
        self, interaction: discord.Interaction, user: discord.Member | None = None
    ) -> None:
        await self.invoke_fun(interaction, "pray", user=user)

    @app_commands.command(
        name="curse",
        description="Giảm một điểm may mắn của thành viên (cooldown 5 phút).",
        extras={"category": "ECONOMY"},
    )
    async def curse_slash(
        self, interaction: discord.Interaction, user: discord.Member
    ) -> None:
        await self.invoke_fun(interaction, "curse", user=user)

    @app_commands.command(
        name="zoo",
        description="Xem bộ sưu tập thú.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def zoo_slash(
        self, interaction: discord.Interaction, user: discord.Member | None = None
    ) -> None:
        await self.invoke_fun(interaction, "zoo", user=user)

    @app_commands.command(
        name="lock",
        description="Khóa thú để không bị bán hoặc hiến tế.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def lock_slash(
        self, interaction: discord.Interaction, animal: str
    ) -> None:
        await self.invoke_fun(interaction, "lock", animal=animal)

    @app_commands.command(
        name="unlock",
        description="Mở khóa thú để cho phép bán hoặc hiến tế.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def unlock_slash(
        self, interaction: discord.Interaction, animal: str
    ) -> None:
        await self.invoke_fun(interaction, "unlock", animal=animal)

    @app_commands.command(
        name="moondex",
        description="Tra cứu các loài thú.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def moondex_slash(
        self, interaction: discord.Interaction, animal: str = "all"
    ) -> None:
        await self.invoke_fun(interaction, "moondex", animal=animal)

    @app_commands.command(
        name="weapon",
        description="Xem danh sách vũ khí và mảnh Weapon Shards.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def weapon_slash(self, interaction: discord.Interaction) -> None:
        await self.invoke_fun(interaction, "weapon")

    @app_commands.command(
        name="sacrifice",
        description="Hiến tế thú lấy Essence.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def sacrifice_slash(
        self,
        interaction: discord.Interaction,
        animal_or_tier: str,
        amount: str = "all",
    ) -> None:
        await self.invoke_fun(
            interaction, "sacrifice", animal_or_tier=animal_or_tier, amount=amount
        )

    @app_commands.command(
        name="sell",
        description="Bán thú không bị khóa lấy MoonCoin.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def sell_slash(
        self,
        interaction: discord.Interaction,
        animal_or_tier: str,
        amount: str = "all",
    ) -> None:
        await self.invoke_fun(
            interaction, "sell", animal_or_tier=animal_or_tier, amount=amount
        )

    @app_commands.command(
        name="ship", description="Xem độ hợp nhau của hai thành viên."
    )
    @app_commands.guild_only()
    async def ship_slash(
        self,
        interaction: discord.Interaction,
        user1: discord.Member,
        user2: discord.Member | None = None,
    ) -> None:
        await self.invoke_fun(interaction, "ship", user1=user1, user2=user2)

    @app_commands.command(name="owoify", description="Đổi câu thành giọng OwO.")
    @app_commands.guild_only()
    async def owoify_slash(
        self, interaction: discord.Interaction, text: str
    ) -> None:
        await self.invoke_fun(interaction, "owoify", text=text)

    @app_commands.command(name="8b", description="Hỏi quả cầu số tám.")
    @app_commands.guild_only()
    async def eight_ball_slash(
        self, interaction: discord.Interaction, question: str
    ) -> None:
        await self.invoke_fun(interaction, "8b", question=question)

    @app_commands.command(
        name="rename",
        description="Đặt tên cho thú trong đội.",
        extras={"category": "ECONOMY"},
    )
    @app_commands.guild_only()
    async def rename_slash(
        self,
        interaction: discord.Interaction,
        slot: app_commands.Range[int, 1, 3],
        new_name: str,
    ) -> None:
        await self.invoke_fun(interaction, "rename", slot=slot, new_name=new_name)

    @app_commands.command(
        name="equip",
        description="Trang bị vũ khí cho đội.",
        extras={"category": "ECONOMY"},
    )
    async def equip_slash(
        self,
        interaction: discord.Interaction,
        weapon_id: str,
        slot: app_commands.Range[int, 1, 3],
    ) -> None:
        await self.invoke_fun(interaction, "equip", weapon_id=weapon_id, slot=slot)

    @app_commands.command(
        name="dismantle",
        description="Tháo vũ khí chưa trang bị lấy Weapon Shards.",
        extras={"category": "ECONOMY"},
    )
    async def dismantle_slash(
        self, interaction: discord.Interaction, weapon_id: str
    ) -> None:
        await self.invoke_fun(interaction, "dismantle", weapon_id=weapon_id)

    @app_commands.command(
        name="team",
        description="Thiết lập đội thú.",
        extras={"category": "ECONOMY"},
    )
    async def team_slash(
        self,
        interaction: discord.Interaction,
        action: Literal["view", "add", "remove"] = "view",
        animal: str = "",
    ) -> None:
        await self.invoke_fun(interaction, "team", action=action, animal=animal)

    @app_commands.command(
        name="huntbot",
        description="Tự động săn thú trả trước MoonCoin và nâng cấp 6 trait.",
        extras={"category": "ECONOMY"},
    )
    async def huntbot_slash(
        self,
        interaction: discord.Interaction,
        action_or_budget: str | None = None,
        trait: str = "",
        levels: app_commands.Range[int, 1, 999] = 1,
    ) -> None:
        await self.invoke_fun(
            interaction,
            "huntbot",
            action_or_budget=action_or_budget,
            trait=trait,
            levels=levels,
        )

    @app_commands.command(
        name="boss",
        description="Xem trận đấu boss.",
        extras={"category": "ECONOMY"},
    )
    async def boss_slash(self, interaction: discord.Interaction) -> None:
        await self.invoke_fun(interaction, "boss")

    @hybrid(with_app_command=False)
    async def ship(
        self,
        ctx: commands.Context,
        user1: discord.Member,
        user2: discord.Member | None = None,
    ) -> None:
        """Xem độ hợp nhau của hai thành viên."""
        other = user2 or ctx.author
        pair = sorted([user1.id, other.id])
        score = int.from_bytes(hashlib.sha256(str(pair).encode()).digest()[:4]) % 101
        await card(ctx, "owo.social", f"{user1.mention} 💗 {other.mention} · {score}%")

    @hybrid(with_app_command=False)
    async def owoify(self, ctx: commands.Context, *, text: str) -> None:
        """Đổi câu thành giọng OwO."""
        await card(ctx, "OwO", re.sub("[rl]", "w", text, flags=re.IGNORECASE) + " OwO")

    @hybrid()
    async def avatar(
        self, ctx: commands.Context, user: discord.Member | None = None
    ) -> None:
        """Xem ảnh đại diện."""
        who = user or ctx.author
        await card(ctx, who.display_name, "", banner_url=who.display_avatar.url)

    @hybrid(name="8b", with_app_command=False)
    async def eight_ball(self, ctx: commands.Context, *, question: str) -> None:
        """Hỏi quả cầu số tám."""
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        answer = self.bot.ledger.random.choice(["yes", "no", "later"])
        await card(ctx, "🎱", f"{question[:500]}\n{t(lang, 'owo.' + answer)}")

    @hybrid()
    async def roll(
        self, ctx: commands.Context, sides: commands.Range[int, 2, 1_000_000] = 6
    ) -> None:
        """Tung xúc xắc."""
        await card(
            ctx, "🎲", f"{self.bot.ledger.random.randint(1, sides):,} / {sides:,}"
        )

    @hybrid()
    async def choose(self, ctx: commands.Context, *, options: str) -> None:
        """Chọn giữa các phương án phân cách bằng dấu phẩy hoặc |."""
        choices = [s.strip() for s in re.split(r"[|,]", options) if s.strip()]
        if len(choices) < 2:
            raise Problem.from_key("owo.options")
        await card(ctx, "🎯", self.bot.ledger.random.choice(choices))


async def setup(bot: Moonys) -> None:
    await bot.add_cog(FunSocial(bot))
    await bot.add_cog(FunTools(bot))
