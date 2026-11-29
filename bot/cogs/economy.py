from __future__ import annotations

import asyncio
import re
import secrets
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.cogs.animals import Animals
from bot.database.adapter import Transaction
from bot.database.models import CoupleData, UserEconomy
from bot.services.accounts import accounts, card
from bot.services.ledger import MAX_ADMIN_AMOUNT, consume
from bot.services.progression import (
    MAX_BET,
    MAX_ENTRY,
    MIN_BET,
    MIN_ENTRY,
    checked_amount,
    gain,
    parse_amount,
    parse_bet_amount,
)
from bot.ui.economy_v2 import (
    BalanceV2View,
    CoinflipV2View,
    GiveConfirmationView,
    LeaderboardV2View,
    ShopV2View,
    build_buy_receipt_v2_card,
    build_earn_v2_card,
    build_rob_v2_card,
)
from bot.ui.games_v2 import game_card, result_status
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    member_of,
    require_guild_owner,
    restriction,
)
from bot.utils.discord_io import Problem, acknowledge, api, attempt, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import guild_lang, t

__all__ = [
    "MAX_BET",
    "MAX_ENTRY",
    "MIN_BET",
    "MIN_ENTRY",
    "Economy",
    "parse_amount",
    "parse_bet_amount",
    "setup",
]

if TYPE_CHECKING:
    from bot.main import Moonys


class DropView(discord.ui.LayoutView):
    def __init__(self, bot: Moonys, guild_id: int, sender_id: int, amount: int, lang: str, token: str) -> None:
        super().__init__(timeout=60)
        self.bot, self.guild_id, self.sender_id, self.amount, self.lang = bot, guild_id, sender_id, amount, lang
        self.lock = asyncio.Lock()
        self.token = token
        self.finished = False
        self.message: discord.Message | None = None
        self.build(t(lang, "economy.drop_open", amount=amount))

    def build(self, text: str, *, active: bool = True) -> None:
        self.clear_items()
        rows = [discord.ui.ActionRow(DropButton())] if active else []
        self.add_item(ComponentV2Factory.build_container(title=t(self.lang, "economy.drop_title"), sections=[text], action_rows=rows))

    async def claim(self, interaction: discord.Interaction) -> None:
        if interaction.user.bot or interaction.user.id == self.sender_id:
            await interaction.response.send_message(view=ComponentV2Factory.build_card(title=t(self.lang, "economy.drop_title"), sections=[t(self.lang, "economy.drop_denied")]), ephemeral=True)
            return
        reason = await restriction(self.bot, interaction.user, interaction.channel, "ECONOMY")
        if reason:
            raise Problem(reason)
        await interaction.response.defer()
        async with self.lock:
            if self.finished:
                return
            def credit(sender: UserEconomy, recipient: UserEconomy) -> bool:
                drop = sender.pending_drops.get(self.token)
                if not drop or drop["expires"] <= self.bot.ledger.clock():
                    return False
                sender.pending_drops.pop(self.token)
                recipient.balance += drop["amount"]
                return True
            claimed = await accounts(self.bot.db, self.guild_id, (self.sender_id, interaction.user.id), credit)
            if not claimed:
                self.build(t(self.lang, "economy.drop_expired"), active=False)
                await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())
                return
            self.finished = True
            self.stop()
            self.build(t(self.lang, "economy.drop_claimed", user=interaction.user.id, amount=self.amount), active=False)
            await interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def refund(self) -> None:
        async with self.lock:
            if self.finished:
                return
            def credit(wallet: UserEconomy) -> None:
                drop = wallet.pending_drops.pop(self.token, None)
                if drop:
                    wallet.balance += drop["amount"]
            await accounts(self.bot.db, self.guild_id, (self.sender_id,), credit)
            self.finished = True
            self.build(t(self.lang, "economy.drop_refunded", amount=self.amount), active=False)

    async def on_timeout(self) -> None:
        await self.refund()
        if self.message:
            await self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())


class DropButton(discord.ui.Button[DropView]):
    def __init__(self) -> None:
        super().__init__(label="💰 Nhặt ngay", style=discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.claim(interaction)


class Economy(MoonCog):
    async def cog_load(self) -> None:
        self.recover_drops.start()

    async def cog_unload(self) -> None:
        self.recover_drops.cancel()

    @tasks.loop(seconds=15)
    async def recover_drops(self) -> None:
        now = int(self.bot.ledger.clock())
        for guild in self.bot.guilds:
            for row in await self.bot.db.ranked(UserEconomy, guild.id, None):
                if not any(drop.get("expires", 0) <= now for drop in row.get("pending_drops", {}).values()):
                    continue
                def refund_expired(wallet: UserEconomy) -> None:
                    for token, drop in list(wallet.pending_drops.items()):
                        if drop.get("expires", 0) <= now:
                            wallet.balance += drop["amount"]
                            del wallet.pending_drops[token]
                await accounts(self.bot.db, guild.id, (row["id"],), refund_expired)

    @recover_drops.before_loop
    async def before_recover_drops(self) -> None:
        await self.bot.wait_until_ready()

    @hybrid("ECONOMY", aliases=["b", "tien", "cash", "balance", "coin", "money"])
    @app_commands.describe(member="Thành viên cần xem ví (bỏ trống để xem ví của bạn)")
    async def bal(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        """Xem số dư MoonCoin và túi đồ của thành viên."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        user = member or ctx.author
        wallet = await self.bot.db.get(UserEconomy, guild.id, user.id)
        couple = (
            await self.bot.db.find(CoupleData, guild.id, wallet.couple)
            if wallet.couple
            else None
        )
        view = BalanceV2View(
            self.bot,
            guild,
            user,
            ctx.author.id,
            wallet,
            couple,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Gửi thẻ ví MoonCoin")

    async def reward(
        self, ctx: commands.Context, action: Literal["daily", "work", "hunt"]
    ) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        body = await self.bot.ledger.earn(guild.id, ctx.author.id, action)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        card = build_earn_v2_card(guild, ctx.author, action, body, wallet, lang=lang)
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi thẻ nhận thưởng")

    @hybrid("ECONOMY", aliases=["d", "diemdanh"])
    async def daily(self, ctx: commands.Context) -> None:
        """Nhận thưởng điểm danh mỗi ngày theo giờ Việt Nam và tích chuỗi."""
        await self.reward(ctx, "daily")

    @hybrid("ECONOMY", aliases=["w", "lamviec"])
    async def work(self, ctx: commands.Context) -> None:
        """Làm việc kiếm MoonCoin và thăng cấp bậc nghề nghiệp."""
        await self.reward(ctx, "work")

    @hybrid("ECONOMY", aliases=["hu", "san"])
    async def hunt(self, ctx: commands.Context) -> None:
        """Săn tìm và bán chiến lợi phẩm mặt trăng."""
        await self.bot.cog(Animals).hunt_animals(ctx)

    @hybrid("ECONOMY", aliases=["s", "cuahang"])
    async def shop(self, ctx: commands.Context) -> None:
        """Xem danh sách vật phẩm trong cửa hàng MoonCoin."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        view = ShopV2View(self.bot, guild, ctx.author, wallet.balance, lang=lang)
        await ComponentV2Factory.send_v2(
            ctx, view, action="Gửi cửa hàng MoonCoin"
        )

    @hybrid("ECONOMY", aliases=["mua"])
    @app_commands.choices(
        item=[
            app_commands.Choice(name="💍 Nhẫn cưới (ring)", value="ring"),
            app_commands.Choice(name="🍀 Bùa may mắn (charm)", value="charm"),
            app_commands.Choice(name="🛡️ Khiên bảo vệ (shield)", value="shield"),
            app_commands.Choice(name="✨ Bình EXP (xp_booster)", value="xp_booster"),
            app_commands.Choice(name="🎁 Hộp bí ẩn (mystery_box)", value="mystery_box"),
            app_commands.Choice(name="🎨 Role màu cá nhân (color)", value="color"),
        ]
    )
    @app_commands.describe(
        item="Vật phẩm muốn mua trong cửa hàng",
        color="Mã màu hex 6 ký tự khi mua role màu cá nhân (VD: 8F83FF)",
    )
    async def buy(
        self,
        ctx: commands.Context,
        item: str,
        color: str = "8F83FF",
    ) -> None:
        """Mua vật phẩm cửa hàng (nhập mã hex 6 ký tự cho role màu cá nhân)."""
        norm_item = item.strip().lower()
        if norm_item == "color" and not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
            raise Problem.from_key("economy.err.hex_color")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if norm_item != "color":
            body = await self.bot.ledger.buy(guild.id, ctx.author.id, norm_item)
        else:
            await acknowledge(ctx)
            async with self.bot.locks.for_key(("color", guild.id, ctx.author.id)):
                body = await self.bot.ledger.buy(guild.id, ctx.author.id, norm_item)
                await self.personal_color(
                    member_of(ctx), discord.Color(int(color.lstrip("#"), 16))
                )
        card = build_buy_receipt_v2_card(guild, ctx.author, body, lang=lang)
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi hóa đơn cửa hàng")

    async def personal_color(
        self, member: discord.Member, color: discord.Color
    ) -> None:
        guild = member.guild
        wallet = await self.bot.db.get(UserEconomy, guild.id, member.id)
        role = guild.get_role(wallet.color_role)
        if role:
            if role.permissions.value or not role.is_assignable() or role.managed:
                raise Problem.from_key("economy.err.color_role_changed")
            await api(
                "Đổi màu role cá nhân", role.edit(color=color, reason="Cửa hàng Moonys")
            )
        else:
            role = await api(
                "Tạo role màu cá nhân",
                guild.create_role(
                    name=f"Moon • {member.id}",
                    color=color,
                    permissions=discord.Permissions.none(),
                    reason="Cửa hàng Moonys",
                ),
            )

            async def remember(tx: Transaction) -> None:
                account = await tx.get(UserEconomy, guild.id, member.id)
                account.color_role = role.id
                await tx.put(account)

            await self.bot.db.mutate(guild.id, (member.id,), remember)
        await api(
            "Gán role màu cá nhân", member.add_roles(role, reason="Cửa hàng Moonys")
        )

    @hybrid("ECONOMY", aliases=["inventory"])
    async def inv(self, ctx: commands.Context) -> None:
        """Xem vật phẩm trong túi."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        lines = [f"{t(lang, 'economy.item_name.' + name)} (`{name}`) × {amount:,}"
                 for name, amount in sorted(wallet.inventory.items()) if amount > 0]
        await card(ctx, "economy.bal.inventory_header", "\n".join(lines) or t(lang, "economy.inventory_empty"))

    @hybrid("ECONOMY")
    @app_commands.choices(
        item=[
            app_commands.Choice(name="✨ Bình EXP (xp_booster)", value="xp_booster"),
            app_commands.Choice(name="🎁 Hộp bí ẩn (mystery_box)", value="mystery_box"),
        ]
    )
    @app_commands.describe(item="Vật phẩm muốn sử dụng trong túi đồ (xp_booster / mystery_box)")
    async def use(self, ctx: commands.Context, item: str) -> None:
        """Sử dụng bình EXP hoặc hộp bí ẩn trong túi đồ."""
        norm = item.strip().lower()
        if norm not in {"xp_booster", "mystery_box"}:
            raise Problem.from_key("economy.err.choose_item")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        if norm == "xp_booster":
            def update(wallet: UserEconomy) -> None:
                consume(wallet, "xp_booster")
                gain(wallet, 100)
            await accounts(self.bot.db, guild.id, (ctx.author.id,), update)
            await card(ctx, "economy.item_name.xp_booster", t(lang, "economy.boost_used"))
            return

        rng = self.bot.ledger.random

        def open_box(wallet: UserEconomy) -> tuple[int, int, str, int]:
            consume(wallet, "mystery_box")
            jackpot = rng.randrange(100) < 20
            coins = rng.randint(900, 1500) if jackpot else rng.randint(250, 750)
            xp_gain = 60 if jackpot else 35
            bonus_item = ""
            if jackpot:
                bonus_item = "charm" if not wallet.inventory.get("charm") else "shield"
                wallet.inventory[bonus_item] = wallet.inventory.get(bonus_item, 0) + 1
            wallet.balance += coins
            gain(wallet, xp_gain)
            return coins, xp_gain, bonus_item, wallet.balance

        coins, xp_gain, bonus_item, new_balance = await accounts(
            self.bot.db, guild.id, (ctx.author.id,), open_box
        )
        bonus_line = (
            t(
                lang,
                "economy.mystery_box_bonus",
                item=t(lang, f"economy.item_name.{bonus_item}"),
            )
            if bonus_item
            else ""
        )
        await card(
            ctx,
            "economy.item_name.mystery_box",
            t(
                lang,
                "economy.mystery_box_used",
                coins=coins,
                xp=xp_gain,
                bonus=bonus_line,
                balance=new_balance,
            ),
        )

    @hybrid("ECONOMY", aliases=["cuop"])
    @app_commands.describe(member="Thành viên bạn muốn thử trộm MoonCoin")
    async def rob(self, ctx: commands.Context, member: discord.Member) -> None:
        """Mạo hiểm trộm MoonCoin từ người chơi khác."""
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        before = (await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)).balance
        body = await self.bot.ledger.rob(guild.id, ctx.author.id, member.id)
        after = (await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)).balance
        if after > before:
            accent = int(V2Palette.SUCCESS)
        elif after < before:
            accent = int(V2Palette.DANGER)
        else:
            accent = int(V2Palette.WARNING)
        card = build_rob_v2_card(
            guild, ctx.author, member, body, accent, lang=lang
        )
        await ComponentV2Factory.send_v2(ctx, card, action="Gửi kết quả cướp MoonCoin")

    @hybrid("ECONOMY", aliases=["cf", "tungxu"])
    @app_commands.describe(
        bet="Số MoonCoin muốn đặt (50 - 250,000, all, half, 1.5k)",
        side="Mặt đồng xu: heads/h/ngua hoặc tails/t/sap (bỏ trống để chọn bằng nút)",
    )
    async def coinflip(self, ctx: commands.Context, bet: str, side: str = "") -> None:
        """Tung đồng xu, chọn ngửa hoặc sấp."""
        sides = {
            "heads": "heads",
            "h": "heads",
            "head": "heads",
            "ngua": "heads",
            "ngửa": "heads",
            "tails": "tails",
            "t": "tails",
            "tail": "tails",
            "sap": "tails",
            "sấp": "tails",
        }
        normalized_side = side.strip().lower()
        if normalized_side and normalized_side not in sides:
            raise Problem.from_key("owo.side")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        games = self.bot.ledger.games
        game = await games.begin(guild.id, ctx.author.id, bet)
        player = discord.utils.escape_markdown(str(ctx.author.display_name))
        settled = False
        try:
            if normalized_side:
                msg = await ComponentV2Factory.send_v2(
                    ctx,
                    game_card(player, game.wager, "coinflip", lang, details=["🪙 …"]),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await asyncio.sleep(0.8)
                landed = self.bot.ledger.random.choice(("heads", "tails"))
                credit = game.wager * 2 if sides[normalized_side] == landed else 0
                await games.finish(game, credit)
                settled = True
            else:
                view = CoinflipV2View(
                    self.bot, guild, ctx.author, game.wager, game=game, lang=lang
                )
                view.interaction = ctx.interaction
                await ComponentV2Factory.send_v2(
                    ctx, view, allowed_mentions=discord.AllowedMentions.none()
                )
                return
        except BaseException:
            if not settled:
                await games.finish(game, game.wager, played=False)
            raise
        result = t(lang, "economy.coinflip_side." + landed)
        if msg:
            status, color = result_status(lang, game.wager, credit)
            await attempt(
                "Hiển thị kết quả tung đồng xu",
                msg.edit(
                    view=game_card(
                        player,
                        game.wager,
                        "coinflip",
                        lang,
                        details=[result],
                        status=status,
                        color=color,
                    )
                ),
            )

    @hybrid("ECONOMY", aliases=["bxh"], with_app_command=False)
    async def leaderboard(self, ctx: commands.Context) -> None:
        """Xem bảng xếp hạng giàu nhất và cặp đôi nhiều điểm yêu nhất."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        rows, caller_rank, caller_value = await self.bot.ledger.ranking_data(
            guild.id, False, caller_id=ctx.author.id
        )
        view = LeaderboardV2View(
            self.bot,
            guild,
            ctx.author.id,
            couples=False,
            rows=rows,
            caller_rank=caller_rank,
            caller_value=caller_value,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx, view, action="Gửi bảng xếp hạng MoonCoin"
        )

    @hybrid(name="setbal")
    @is_guild_owner()
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Đặt số dư (Set)", value="set"),
            app_commands.Choice(name="Cộng thêm (Add)", value="add"),
            app_commands.Choice(name="Trừ bớt (Remove)", value="remove"),
        ]
    )
    @app_commands.describe(
        user="Thành viên cần điều chỉnh số dư MoonCoin",
        action="Thao tác: Đặt số dư (set), Cộng thêm (add), hoặc Trừ bớt (remove)",
        amount="Số MoonCoin áp dụng (0 - 100,000,000,000)",
    )
    async def setbal(
        self,
        ctx: commands.Context,
        user: discord.Member,
        action: str,
        amount: str,
    ) -> None:
        """Đặt, cộng hoặc trừ số dư MoonCoin của thành viên."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        if user.bot:
            raise Problem.from_key("economy.err.human_member")
        lang = await guild_lang(self.bot, guild.id)
        norm_action = str(action).strip().lower()
        if norm_action not in ("set", "add", "remove"):
            raise Problem.from_key("economy.err.setbal_action")
        parsed = checked_amount(amount, MAX_ADMIN_AMOUNT, zero=True)

        previous, delta, new_balance = await self.bot.ledger.adjust_balance(
            guild.id,
            user.id,
            norm_action,  # type: ignore[arg-type]
            parsed,
        )
        delta_text = f"+{delta:,}" if delta > 0 else f"{delta:,}"
        await respond(
            ctx,
            t(lang, "economy.setbal_title"),
            t(
                lang,
                "economy.setbal_body",
                user=user.mention,
                action=t(lang, f"economy.setbal_action.{norm_action}"),
                previous=previous,
                delta=delta_text,
                new_balance=new_balance,
                actor=ctx.author.mention,
            ),
            Tone.SUCCESS,
            lang=lang,
        )


    @hybrid("ECONOMY", aliases=["pay", "chuyentien"])
    async def give(self, ctx: commands.Context, member: discord.Member, amount: str) -> None:
        """Chuyển MoonCoin cho một thành viên."""
        guild = guild_of(ctx)
        if member.bot:
            raise Problem.from_key("economy.err.human_member")
        if member.id == ctx.author.id:
            raise Problem.from_key("economy.err.choose_other")
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        value = checked_amount(amount, wallet.balance)
        lang = await guild_lang(self.bot, guild.id)
        view = GiveConfirmationView(self.bot, guild, member_of(ctx), member, value, lang=lang)
        view.interaction = ctx.interaction
        await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())

    @hybrid("ECONOMY")
    async def drop(self, ctx: commands.Context, amount: str) -> None:
        """Thả MoonCoin cho người khác nhặt trong 60 giây."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        token = secrets.token_hex(12)
        def debit(wallet: UserEconomy) -> int:
            value = checked_amount(amount, wallet.balance)
            wallet.balance -= value
            wallet.pending_drops[token] = {"amount": value, "expires": int(self.bot.ledger.clock()) + 60}
            return value
        value = await accounts(self.bot.db, guild.id, (ctx.author.id,), debit)
        view = DropView(self.bot, guild.id, ctx.author.id, value, lang, token)
        try:
            view.message = await ComponentV2Factory.send_v2(ctx, view, allowed_mentions=discord.AllowedMentions.none())
            if view.message is None:
                await view.refund()
                view.stop()
        except Exception:
            await view.refund()
            raise

    @hybrid("ECONOMY")
    async def bank(self, ctx: commands.Context, action: Literal["deposit", "withdraw", "view"] = "view", amount: str = "all") -> None:
        """Xem ngân hàng cá nhân, nạp hoặc rút MoonCoin."""
        await self._bank(ctx, action, amount)

    async def _bank(self, ctx: commands.Context, action: Literal["deposit", "withdraw", "view"], amount: str) -> None:
        def change(user: UserEconomy) -> str:
            if action != "view":
                value = checked_amount(amount, user.balance if action == "deposit" else user.bank)
                delta = value if action == "deposit" else -value
                user.balance -= delta
                user.bank += delta
            return f"👛 {user.balance:,} MC · 🏦 {user.bank:,} MC"

        result = await accounts(self.bot.db, guild_of(ctx).id, (ctx.author.id,), change)
        await card(ctx, "owo.bank", result)

    @commands.command(name="dep", extras={"category": "ECONOMY"})
    async def deposit(self, ctx: commands.Context, amount: str) -> None:
        """Nạp MoonCoin vào ngân hàng cá nhân."""
        await self._bank(ctx, "deposit", amount)

    @commands.command(name="with", extras={"category": "ECONOMY"})
    async def withdraw(self, ctx: commands.Context, amount: str) -> None:
        """Rút MoonCoin từ ngân hàng cá nhân."""
        await self._bank(ctx, "withdraw", amount)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Economy(bot))
