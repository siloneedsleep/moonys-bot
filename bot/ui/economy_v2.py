from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Literal, cast

import discord

from bot.database.models import CoupleData, UserEconomy
from bot.services.accounts import accounts, is_give_limit_exempt
from bot.services.games import Round
from bot.services.ledger import CATALOG, JOB_KEYS
from bot.services.progression import refresh, transfer
from bot.ui.games_v2 import game_container, result_status
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    render_progress_bar,
    user_avatar_url,
)
from bot.ui.views import MoonModal
from bot.utils.checks import restriction
from bot.utils.discord_io import Problem, acknowledge, attempt
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.cogs.economy import Economy
    from bot.main import Moonys

PODIUM_MEDALS = ("🥇", "🥈", "🥉")
ITEM_EMOJIS: dict[str, str] = {
    "ring": "💍",
    "charm": "🍀",
    "shield": "🛡️",
    "xp_booster": "✨",
    "mystery_box": "🎁",
    "color": "🎨",
}
ShopCategory = Literal["all", "rings", "items", "perks"]


class GiveButton(discord.ui.Button["GiveConfirmationView"]):
    def __init__(self, confirm: bool, lang: str) -> None:
        super().__init__(
            label=t(lang, "give.confirm" if confirm else "give.cancel"),
            style=discord.ButtonStyle.success if confirm else discord.ButtonStyle.secondary,
            emoji="✅" if confirm else "✖️",
        )
        self.confirm = confirm

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.decide(interaction, self.confirm)


class GiveConfirmationView(BaseV2LayoutView):
    def __init__(self, bot: Moonys, guild: discord.Guild, sender: discord.Member,
                 recipient: discord.Member, amount: int, *, lang: str = DEFAULT_LANGUAGE) -> None:
        super().__init__(author_id=sender.id, lang=lang, timeout=60.0)
        self.bot, self.guild, self.sender, self.recipient = bot, guild, sender, recipient
        self.amount = amount
        self._lock = asyncio.Lock()
        self._build("give.prompt", V2Palette.WARNING, controls=True)

    def _build(self, key: str, color: V2Palette, *, controls: bool = False, error: str = "") -> None:
        self.clear_items()
        detail = t(self.lang, key, sender=self.sender.mention, recipient=self.recipient.mention,
                   amount=self.amount, error=error)
        rows = [discord.ui.ActionRow(GiveButton(True, self.lang), GiveButton(False, self.lang))] if controls else []
        self.add_item(ComponentV2Factory.build_container(
            title=t(self.lang, "owo.give"), emoji="💸", sections=[detail],
            action_rows=rows, accent_color=color, thumbnail_url=user_avatar_url(self.sender),
        ))

    async def decide(self, interaction: discord.Interaction, confirm: bool) -> None:
        if not await self.interaction_check(interaction):
            return
        if interaction.message is not None:
            self.message = interaction.message
        if not interaction.response.is_done():
            await interaction.response.defer()
        async with self._lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            self.lang = await guild_lang(self.bot, self.guild.id)
            if confirm:
                try:
                    reason = await restriction(self.bot, interaction.user, interaction.channel, "ECONOMY")
                    if reason:
                        raise Problem(reason)
                    sender = self.guild.get_member(self.sender.id)
                    recipient = self.guild.get_member(self.recipient.id)
                    if sender is None or recipient is None or recipient.bot:
                        raise Problem.from_key("give.member_unavailable")
                    exempt = await is_give_limit_exempt(self.bot, sender)
                    receiver_exempt = await is_give_limit_exempt(self.bot, recipient)
                    await accounts(self.bot.db, self.guild.id, (sender.id, recipient.id),
                                   lambda a, b: transfer(a, b, str(self.amount), exempt, self.bot.ledger.clock(), receiver_exempt))
                except Problem as exc:
                    self.done = True
                    self.stop()
                    self._build("give.failed", V2Palette.DANGER, error=exc.render(self.lang))
                else:
                    self.done = True
                    self.stop()
                    self._build("give.success", V2Palette.SUCCESS)
            else:
                self.done = True
                self.stop()
                self._build("give.cancelled", V2Palette.SLATE)
            await ComponentV2Factory.edit_v2(interaction, self, allowed_mentions=discord.AllowedMentions.none())

    async def on_timeout(self) -> None:
        async with self._lock:
            if self.done:
                return
            self.done = True
            self.stop()
            self._build("give.expired", V2Palette.SLATE)
            if self.message is not None:
                await attempt("Đóng xác nhận chuyển tiền", self.message.edit(view=self, allowed_mentions=discord.AllowedMentions.none()))
            elif self.interaction is not None:
                await attempt("Đóng xác nhận chuyển tiền", self.interaction.edit_original_response(view=self, allowed_mentions=discord.AllowedMentions.none()))


SHOP_CATEGORIES: dict[ShopCategory, tuple[str, ...]] = {
    "all": ("ring", "charm", "shield", "xp_booster", "mystery_box", "color"),
    "rings": ("ring",),
    "items": ("charm", "shield", "xp_booster", "mystery_box"),
    "perks": ("color",),
}
CATEGORY_BUTTONS: tuple[tuple[ShopCategory, str, str], ...] = (
    ("rings", "💍", "economy.shop.cat.rings"),
    ("items", "🛡️", "economy.shop.cat.items"),
    ("perks", "🎨", "economy.shop.cat.perks"),
)


_avatar_url = user_avatar_url
_guild_icon_url = guild_icon_url


class LeaderboardTabButton(discord.ui.Button["LeaderboardV2View"]):
    def __init__(
        self,
        kind: Literal["rich", "couples"],
        label: str,
        *,
        emoji: str,
        active: bool,
    ) -> None:
        super().__init__(
            label=label[:80],
            emoji=emoji,
            style=(
                discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary
            ),
        )
        self.kind = kind

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.switch_tab(interaction, self.kind)


class LeaderboardV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        caller_id: int,
        *,
        couples: bool = False,
        rows: Sequence[dict[str, Any]] = (),
        caller_rank: int | None = None,
        caller_value: int = 0,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=caller_id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.caller_id = caller_id
        self.couples = couples
        self.rows = list(rows)
        self.caller_rank = caller_rank
        self.caller_value = caller_value
        self._lock = asyncio.Lock()
        self._build()

    def _build(self) -> None:
        self.clear_items()
        accent = V2Palette.LOVE if self.couples else V2Palette.GOLD
        title = t(
            self.lang,
            "economy.lb.title_couples" if self.couples else "economy.lb.title_rich",
        )
        subtitle = t(
            self.lang,
            "economy.lb.subtitle_couples"
            if self.couples
            else "economy.lb.subtitle_rich",
            count=len(self.rows),
        )
        unit = t(
            self.lang,
            "economy.leaderboard_unit_love"
            if self.couples
            else "economy.leaderboard_unit_coin",
        )

        lines: list[str] = []
        for idx, row in enumerate(self.rows, 1):
            badge = PODIUM_MEDALS[idx - 1] if idx <= 3 else f"`#{idx}`"
            who = (
                " 💞 ".join(f"<@{p}>" for p in row.get("partners", ()))
                if self.couples
                else f"<@{row['id']}>"
            )
            value = int(row.get("love_points" if self.couples else "balance", 0))
            lines.append(f"{badge} {who} • `{value:,}` {unit}")

        body = "\n".join(lines) if lines else t(self.lang, "economy.leaderboard_empty")
        footer = (
            t(
                self.lang,
                "economy.lb.footer_ranked",
                rank=self.caller_rank,
                value=self.caller_value,
                unit=unit,
            )
            if self.caller_rank is not None
            else t(self.lang, "economy.lb.footer_unranked")
        )
        controls = discord.ui.ActionRow(
            LeaderboardTabButton(
                "rich",
                t(self.lang, "economy.lb.btn_rich"),
                emoji="🪙",
                active=not self.couples,
            ),
            LeaderboardTabButton(
                "couples",
                t(self.lang, "economy.lb.btn_couples"),
                emoji="💍",
                active=self.couples,
            ),
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=title,
                subtitle=subtitle,
                sections=[body],
                thumbnail_url=_guild_icon_url(self.guild),
                action_rows=[controls],
                accent_color=accent,
                footer_text=footer,
                brand=self.guild.name,
            )
        )

    async def switch_tab(
        self, interaction: discord.Interaction, kind: Literal["rich", "couples"]
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        async with self._lock:
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, "ECONOMY"
            )
            if reason:
                raise Problem(reason)
            self.couples = kind == "couples"
            self.lang = await guild_lang(self.bot, self.guild.id)
            rows, rank, val = await self.bot.ledger.ranking_data(
                self.guild.id, self.couples, caller_id=self.caller_id
            )
            self.rows = rows
            self.caller_rank = rank
            self.caller_value = val
            self._build()
            await ComponentV2Factory.edit_v2(interaction, self)


class BalanceActionButton(discord.ui.Button["BalanceV2View"]):
    def __init__(
        self,
        action: Literal["daily", "work", "shop"],
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class BalanceV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        target: discord.abc.User,
        caller_id: int,
        wallet: UserEconomy,
        couple: CoupleData | None = None,
        *,
        notice: str | None = None,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=caller_id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.target = target
        self.caller_id = caller_id
        self.wallet = wallet
        self.couple = couple
        self.notice = notice
        self._lock = asyncio.Lock()
        self._build()

    def _build(self) -> None:
        self.clear_items()
        bank = self.couple.bank if self.couple is not None else 0
        net = self.wallet.balance + self.wallet.bank
        bank_text = (
            t(self.lang, "economy.bal.bank_value", bank=bank)
            if self.couple is not None
            else t(self.lang, "economy.bal.not_married")
        )
        wealth_block = "\n".join(
            [
                t(self.lang, "economy.bal.wealth_header"),
                t(
                    self.lang,
                    "economy.bal.wealth_body",
                    cash=self.wallet.balance,
                    bank_text=bank_text,
                    net=net,
                ),
            ]
        )
        if self.couple is not None:
            wealth_block += "\n" + t(self.lang, "economy.bal.combined", total=net + bank)

        tier = min(len(JOB_KEYS) - 1, self.wallet.jobs // 5)
        job_title = t(self.lang, JOB_KEYS[tier])
        streak_bar = render_progress_bar(min(self.wallet.streak, 10), 10)
        progress_block = "\n".join(
            [
                t(self.lang, "economy.bal.progress_header"),
                t(
                    self.lang,
                    "economy.bal.progress_body",
                    bar=streak_bar,
                    streak=self.wallet.streak,
                    job=job_title,
                    jobs=self.wallet.jobs,
                ),
            ]
        )

        inv_items = [
            f"• {t(self.lang, f'economy.item_name.{k}')}: `×{v}`"
            for k, v in self.wallet.inventory.items()
            if v
        ]
        inv_text = "\n".join(inv_items) or t(self.lang, "economy.inventory_empty")
        inventory_block = f"{t(self.lang, 'economy.bal.inventory_header')}\n{inv_text}"

        sections: list[str] = []
        if self.notice:
            sections.append(f"> ✅ {self.notice}")
        refresh(self.wallet, time.time())
        limit = self.wallet.level * 25_000
        start = 100 * self.wallet.level ** 2 if self.wallet.level > 1 else 0
        end = 100 * (self.wallet.level + 1) ** 2
        profile = t(self.lang, "owo.profile", bank=self.wallet.bank, level=self.wallet.level, xp=self.wallet.xp, end=end,
                    bar=render_progress_bar(self.wallet.xp - start, end - start), send=max(0, limit-self.wallet.daily_given_amount),
                    receive=max(0, limit-self.wallet.daily_received_amount))
        sections.extend([wealth_block, profile, progress_block, inventory_block])

        rows: list[discord.ui.ActionRow[Any]] = []
        if self.target.id == self.caller_id:
            rows.append(
                discord.ui.ActionRow(
                    BalanceActionButton(
                        "daily",
                        t(self.lang, "economy.bal.btn_daily"),
                        emoji="💵",
                        style=discord.ButtonStyle.success,
                    ),
                    BalanceActionButton(
                        "work",
                        t(self.lang, "economy.bal.btn_work"),
                        emoji="💼",
                        style=discord.ButtonStyle.primary,
                    ),
                    BalanceActionButton(
                        "shop",
                        t(self.lang, "economy.bal.btn_shop"),
                        emoji="🏪",
                        style=discord.ButtonStyle.secondary,
                    ),
                )
            )

        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "economy.bal.title", name=self.target.display_name),
                emoji="💳",
                subtitle=t(self.lang, "economy.bal.subtitle"),
                sections=sections,
                thumbnail_url=_avatar_url(self.target),
                action_rows=rows,
                accent_color=V2Palette.GOLD,
                footer_text=t(self.lang, "economy.bal.footer", user_id=self.target.id),
                brand=self.guild.name,
            )
        )

    async def handle_action(
        self,
        interaction: discord.Interaction,
        action: Literal["daily", "work", "shop"],
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        reason = await restriction(
            self.bot, interaction.user, interaction.channel, "ECONOMY"
        )
        if reason:
            raise Problem(reason)
        self.lang = await guild_lang(self.bot, self.guild.id)

        if action == "shop":
            wallet = await self.bot.db.get(UserEconomy, self.guild.id, self.caller_id)
            shop_view = ShopV2View(
                self.bot,
                self.guild,
                interaction.user,
                wallet.balance,
                lang=self.lang,
            )
            await ComponentV2Factory.send_v2(
                interaction,
                shop_view,
                private=True,
                action="Mở cửa hàng MoonCoin",
            )
            return

        async with self.bot.locks.for_key(("econ", self.guild.id, self.caller_id)):
            earned = await self.bot.ledger.earn(self.guild.id, self.caller_id, action)
            self.wallet = await self.bot.db.get(
                UserEconomy, self.guild.id, self.caller_id
            )
            self.couple = (
                await self.bot.db.find(CoupleData, self.guild.id, self.wallet.couple)
                if self.wallet.couple
                else None
            )
            self.notice = earned
            self._build()
            await ComponentV2Factory.edit_v2(interaction, self)


class ColorHexModal(MoonModal):
    def __init__(
        self, shop_view: ShopV2View, member: discord.Member, lang: str
    ) -> None:
        super().__init__(
            title=t(lang, "economy.shop.color_modal_title")[:45], timeout=300
        )
        self.shop_view = shop_view
        self.member = member
        self.color_input: discord.ui.TextInput = discord.ui.TextInput(
            default="8F83FF",
            placeholder="8F83FF",
            required=True,
            max_length=7,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "economy.shop.color_modal_label")[:45],
                component=self.color_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.color_input.value.strip()
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", raw):
            raise Problem.from_key("economy.err.hex_color")
        reason = await restriction(
            self.shop_view.bot, interaction.user, interaction.channel, "ECONOMY"
        )
        if reason:
            raise Problem(reason)
        if not interaction.response.is_done():
            await interaction.response.defer()
        guild = self.shop_view.guild
        async with self.shop_view.bot.locks.for_key(("color", guild.id, self.member.id)):
            receipt = await self.shop_view.bot.ledger.buy(
                guild.id, self.member.id, "color"
            )
            econ = cast("Economy | None", self.shop_view.bot.get_cog("Economy"))
            if econ is None:
                raise Problem.from_key("errors.module_unavailable", module="Economy")
            await econ.personal_color(
                self.member, discord.Color(int(raw.lstrip("#"), 16))
            )
            wallet = await self.shop_view.bot.db.get(
                UserEconomy, guild.id, self.member.id
            )
            self.shop_view.balance = wallet.balance
            self.shop_view.notice = receipt
            self.shop_view.lang = await guild_lang(self.shop_view.bot, guild.id)
            self.shop_view._build()
            await ComponentV2Factory.edit_v2(interaction, self.shop_view)


class ShopCategoryButton(discord.ui.Button["ShopV2View"]):
    def __init__(
        self,
        category: ShopCategory,
        label: str,
        *,
        emoji: str,
        active: bool,
    ) -> None:
        super().__init__(
            label=label[:80],
            emoji=emoji,
            style=(
                discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary
            ),
        )
        self.category = category

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.switch_category(interaction, self.category)


class ShopBuySelect(discord.ui.Select["ShopV2View"]):
    def __init__(self, item_keys: Sequence[str], lang: str) -> None:
        options = [
            discord.SelectOption(
                label=f"{t(lang, f'economy.item_name.{k}')} — {CATALOG[k].price:,} MoonCoin"[
                    :100
                ],
                value=k,
                description=t(lang, CATALOG[k].description_key)[:100],
            )
            for k in item_keys
            if k in CATALOG
        ]
        super().__init__(
            placeholder=t(lang, "economy.shop.select_placeholder")[:150],
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.buy_item(interaction, self.values[0])


class ShopV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        caller: discord.abc.User,
        balance: int,
        *,
        category: ShopCategory = "all",
        notice: str | None = None,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=caller.id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.caller = caller
        self.balance = balance
        self.category: ShopCategory = category
        self.notice = notice
        self._lock = asyncio.Lock()
        self._build()

    def _build(self) -> None:
        self.clear_items()
        item_keys = SHOP_CATEGORIES[self.category]
        rows_text = [
            f"▸ **{t(self.lang, f'economy.item_name.{name}')}** (`{name}`) • `{CATALOG[name].price:,}` MoonCoin\n"
            f"• {t(self.lang, CATALOG[name].description_key)}"
            for name in item_keys
        ]
        sections: list[str] = []
        if self.notice:
            sections.append(f"> ✅ {self.notice}")
        cat_label = t(self.lang, f"economy.shop.cat.{self.category}")
        sections.append(f"**{cat_label}**\n\n" + "\n\n".join(rows_text))

        cat_buttons = discord.ui.ActionRow(
            *(
                ShopCategoryButton(
                    cat,
                    t(self.lang, key),
                    emoji=emoji,
                    active=self.category == cat,
                )
                for cat, emoji, key in CATEGORY_BUTTONS
            )
        )
        buy_select = discord.ui.ActionRow(ShopBuySelect(item_keys, self.lang))
        thumb = _guild_icon_url(self.guild) or _avatar_url(self.caller)
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "economy.shop_title"),
                emoji="🏪",
                subtitle=t(self.lang, "economy.shop.subtitle", balance=self.balance),
                sections=sections,
                thumbnail_url=thumb,
                action_rows=[cat_buttons, buy_select],
                accent_color=V2Palette.GOLD,
                footer_text=t(self.lang, "economy.shop.footer"),
                brand=self.guild.name,
            )
        )

    async def switch_category(
        self, interaction: discord.Interaction, category: ShopCategory
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        async with self._lock:
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, "ECONOMY"
            )
            if reason:
                raise Problem(reason)
            self.category = "all" if self.category == category else category
            self.lang = await guild_lang(self.bot, self.guild.id)
            wallet = await self.bot.db.get(UserEconomy, self.guild.id, self.caller.id)
            self.balance = wallet.balance
            self._build()
            await ComponentV2Factory.edit_v2(interaction, self)

    async def buy_item(self, interaction: discord.Interaction, item_key: str) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        reason = await restriction(
            self.bot, interaction.user, interaction.channel, "ECONOMY"
        )
        if reason:
            raise Problem(reason)
        self.lang = await guild_lang(self.bot, self.guild.id)
        if item_key == "color":
            member = (
                interaction.user
                if isinstance(interaction.user, discord.Member)
                else self.guild.get_member(interaction.user.id)
            )
            if member is None:
                raise Problem.from_key("checks.guild_only")
            await interaction.response.send_modal(
                ColorHexModal(self, member, self.lang)
            )
            return

        async with self.bot.locks.for_key(("econ", self.guild.id, self.caller.id)):
            receipt = await self.bot.ledger.buy(self.guild.id, self.caller.id, item_key)
            wallet = await self.bot.db.get(UserEconomy, self.guild.id, self.caller.id)
            self.balance = wallet.balance
            self.notice = receipt
            self._build()
            await ComponentV2Factory.edit_v2(interaction, self)


class CoinflipSideButton(discord.ui.Button["CoinflipV2View"]):
    def __init__(
        self,
        side: Literal["heads", "tails"],
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style)
        self.side = side

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.flip(interaction, self.side)


class CoinflipV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        caller: discord.abc.User,
        bet: int,
        *,
        lang: str = DEFAULT_LANGUAGE,
        game: Round,
        timeout: float = 45.0,
    ) -> None:
        super().__init__(author_id=caller.id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.caller = caller
        self.game = game
        self.bet = bet
        self._lock = asyncio.Lock()
        self._build_prompt()

    async def on_timeout(self) -> None:
        async with self._lock:
            if not self.done:
                await self.bot.ledger.games.finish(self.game, 0)
                self.done = True
                self.stop()
                self._build_result(None, 0)
                if self.message:
                    await attempt("Đóng tung xu hết giờ", self.message.edit(view=self))
                elif self.interaction:
                    await attempt(
                        "Đóng tung xu hết giờ",
                        self.interaction.edit_original_response(view=self),
                    )

    def _build_prompt(self) -> None:
        self.clear_items()
        controls = discord.ui.ActionRow(
            CoinflipSideButton(
                "heads",
                t(self.lang, "economy.coinflip_side.heads"),
                emoji="🪙",
                style=discord.ButtonStyle.primary,
            ),
            CoinflipSideButton(
                "tails",
                t(self.lang, "economy.coinflip_side.tails"),
                emoji="🦅",
                style=discord.ButtonStyle.secondary,
            ),
        )
        self.add_item(
            game_container(
                discord.utils.escape_markdown(str(self.caller.display_name)), self.bet, "coinflip", self.lang,
                details=["🪙  ◯  /  🦅"], status=t(self.lang, "game.coinflip_pick"),
            )
        )
        self.add_item(controls)

    def _build_result(self, landed: str | None, credit: int) -> None:
        status, color = result_status(self.lang, self.bet, credit)
        details = [t(self.lang, "economy.coinflip_side." + landed)] if landed else []
        if landed is None:
            status = t(self.lang, "owo.forfeit") + "\n" + status
        self.clear_items()
        self.add_item(game_container(
            discord.utils.escape_markdown(str(self.caller.display_name)), self.bet, "coinflip", self.lang,
            details=details, status=status, color=color,
        ))

    async def flip(
        self, interaction: discord.Interaction, side: Literal["heads", "tails"]
    ) -> None:
        if not await self.interaction_check(interaction):
            return
        if interaction.message is not None:
            self.message = interaction.message
        await acknowledge(interaction)
        async with self._lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, "ECONOMY"
            )
            if reason:
                raise Problem(reason)
            self.lang = await guild_lang(self.bot, self.guild.id)
            landed = self.bot.ledger.random.choice(("heads", "tails"))
            won = side == landed
            credit = self.bet * 2 if won else 0
            await asyncio.sleep(0.8)
            await self.bot.ledger.games.finish(self.game, credit)
            self.done = True
            self.stop()
            self._build_result(landed, credit)
            await ComponentV2Factory.edit_v2(interaction, self)


def build_earn_v2_card(
    guild: discord.Guild,
    member: discord.abc.User,
    action: Literal["daily", "work", "hunt"],
    body: str,
    wallet: UserEconomy,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    extra_lines: list[str] = []
    if action == "daily":
        extra_lines.append(
            t(
                lang,
                "economy.earn.streak_line",
                bar=render_progress_bar(min(wallet.streak, 10), 10),
                streak=wallet.streak,
            )
        )
    elif action == "work":
        shift_progress = 5 if (wallet.jobs > 0 and wallet.jobs % 5 == 0) else wallet.jobs % 5
        extra_lines.append(
            t(
                lang,
                "economy.earn.job_line",
                bar=render_progress_bar(shift_progress, 5, width=5),
                jobs=wallet.jobs,
            )
        )
    elif wallet.inventory.get("charm", 0) > 0:
        extra_lines.append(t(lang, "economy.earn.charm_active"))

    emoji = {"daily": "💵", "work": "💼", "hunt": "🏹"}[action]
    sections = [body, *extra_lines]
    return ComponentV2Factory.build_card(
        title=t(lang, f"economy.title.{action}"),
        emoji=emoji,
        sections=sections,
        thumbnail_url=_avatar_url(member),
        accent_color=V2Palette.SUCCESS,
        footer_text=member.display_name,
        brand=guild.name,
        lang=lang,
    )


def build_buy_receipt_v2_card(
    guild: discord.Guild,
    member: discord.abc.User,
    body: str,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "economy.receipt_title"),
        emoji="🧾",
        sections=[body],
        thumbnail_url=_avatar_url(member),
        accent_color=V2Palette.SUCCESS,
        footer_text=member.display_name,
        brand=guild.name,
        lang=lang,
    )


def build_rob_v2_card(
    guild: discord.Guild,
    member: discord.abc.User,
    target: discord.abc.User,
    detail: str,
    accent_color: int,
    *,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=t(lang, "economy.rob_title"),
        emoji="🦹",
        subtitle=f"{member.mention} ▸ {target.mention}",
        sections=[detail],
        thumbnail_url=_avatar_url(target),
        accent_color=accent_color,
        footer_text=t(lang, "economy.rob.footer"),
        brand=guild.name,
        lang=lang,
    )
