from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import CoupleData, UserEconomy
from bot.services.ledger import (
    HOUSE_TIER_KEYS,
    MAX_HOUSE_TIER,
    OWNER_RING_ID,
    OWNER_RING_NAME,
    has_any_wedding_ring,
)
from bot.ui.marriage_v2 import (
    DivorceV2View,
    HomeV2View,
    ProposalV2View,
    build_couple_bank_v2_card,
    build_marriage_certificate_file,
    is_owner_couple_record,
    load_couple_for_user,
)
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_owner_id,
    is_owner_bot_user,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang

if TYPE_CHECKING:
    from bot.main import Moonys

__all__ = (
    "HOUSE_TIER_KEYS",
    "MAX_HOUSE_TIER",
    "OWNER_RING_ID",
    "OWNER_RING_NAME",
    "Marriage",
    "setup",
)


class Marriage(MoonCog):
    async def _is_owner_bot_user(self, user_id: int) -> bool:
        return await is_owner_bot_user(self.bot, user_id)

    async def _is_owner_couple(self, partner_1: int, partner_2: int) -> bool:
        return await self._is_owner_bot_user(partner_1) or await self._is_owner_bot_user(
            partner_2
        )

    @hybrid("MARRIAGE", aliases=["cuoi", "kethon"])
    @app_commands.describe(member="Thành viên bạn muốn gửi lời cầu hôn")
    async def marry(self, ctx: commands.Context, member: discord.Member) -> None:
        """Gửi lời cầu hôn bằng nhẫn cưới."""
        if member == ctx.author or member.bot:
            raise Problem.from_key("marriage.err.other_human")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        partner = await self.bot.db.get(UserEconomy, guild.id, member.id)
        is_owner_couple = await self._is_owner_couple(ctx.author.id, member.id)
        if (
            not wallet.couple
            and not partner.couple
            and not is_owner_couple
            and not has_any_wedding_ring(wallet)
        ):
            events_cog = self.bot.get_cog("TetEvents")
            if (
                events_cog is not None
                and hasattr(events_cog, "is_free_wedding_ring_active")
                and await events_cog.is_free_wedding_ring_active(guild.id)
            ):
                async def _grant_free_ring(tx: Any) -> UserEconomy:
                    w = await tx.get(UserEconomy, guild.id, ctx.author.id)
                    if not has_any_wedding_ring(w):
                        w.inventory["ring"] = int(w.inventory.get("ring", 0)) + 1
                        await tx.put(w)
                    return w

                wallet = await self.bot.db.mutate(guild.id, (ctx.author.id,), _grant_free_ring)
        if (
            wallet.couple
            or partner.couple
            or (not is_owner_couple and not has_any_wedding_ring(wallet))
        ):
            raise Problem.from_key("marriage.err.single_and_ring")
        view = ProposalV2View(
            self.bot,
            guild,
            ctx.author,
            member,
            is_owner_couple=is_owner_couple,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions(users=True),
            action="Gửi lời cầu hôn",
        )

    async def _resolve_partner_plain_name(
        self, guild: discord.Guild, partner_id: int
    ) -> str:
        member = guild.get_member(partner_id)
        if member is not None:
            raw_name = member.display_name or member.name
        else:
            user = self.bot.get_user(partner_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(partner_id)
                except discord.HTTPException:
                    user = None
            raw_name = (
                (user.global_name or user.name)
                if user is not None
                else f"Người thương #{partner_id}"
            )
        return discord.utils.escape_mentions(raw_name)

    @hybrid("MARRIAGE", aliases=["lv", "yeu"])
    async def love(self, ctx: commands.Context) -> None:
        """Gửi 1 điểm yêu thương ngọt ngào cho người bạn đời."""
        guild = guild_of(ctx)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        existing = (
            await self.bot.db.find(CoupleData, guild.id, wallet.couple)
            if wallet.couple
            else None
        )
        owner_privilege = (
            await is_owner_couple_record(self.bot, existing)
            if existing is not None
            else False
        )
        status, _couple, payload_int, sweet_line = await self.bot.ledger.send_love_point(
            guild.id,
            ctx.author.id,
            owner_privilege=owner_privilege,
        )
        if status == "single":
            await ctx.send(
                "💞 Bạn hiện đang độc thân! Hãy dùng lệnh `/marry @người_ấy` để kết hôn trước khi gửi điểm yêu thương nhé.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if status == "cooldown":
            await ctx.send(
                f"⏳ Bạn vừa gửi điểm yêu thương gần đây rồi! Hãy chờ <t:{payload_int}:R> để tiếp tục gửi lời yêu thương nhé 💕",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        partner_name = await self._resolve_partner_plain_name(guild, payload_int)
        papa_suffix = (
            " *(Dạ papa, con đã gửi trọn vẹn yêu thương giúp papa rồi ạ!)*"
            if is_bot_owner_id(ctx.author.id, bot=self.bot)
            else ""
        )
        await ctx.send(
            f"Người thân yêu {ctx.author.mention} đã gửi 1 điểm yêu thương cho {partner_name}. {sweet_line}{papa_suffix}",
            allowed_mentions=discord.AllowedMentions(
                users=[ctx.author],
                roles=False,
                everyone=False,
                replied_user=False,
            ),
        )

    @hybrid("MARRIAGE", name="couple-bank", aliases=["cb", "nganhang"])
    @app_commands.choices(
        action=[
            app_commands.Choice(
                name="📥 Nạp vào ngân hàng chung (deposit)", value="deposit"
            ),
            app_commands.Choice(
                name="📤 Rút về ví cá nhân (withdraw)", value="withdraw"
            ),
        ]
    )
    @app_commands.describe(
        action="Chọn nạp vào (deposit) hoặc rút ra (withdraw)",
        amount="Số MoonCoin muốn nạp hoặc rút",
    )
    async def bank(self, ctx: commands.Context, action: str, amount: str) -> None:
        """Nạp hoặc rút MoonCoin giữa ví cá nhân và ngân hàng chung."""
        norm_action = action.strip().lower()
        if norm_action not in ("deposit", "withdraw"):
            raise Problem.from_key("marriage.err.unknown_op")
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        moved, detail = await self.bot.ledger.bank_move(
            guild.id, ctx.author.id, norm_action, amount
        )
        couple = await load_couple_for_user(self.bot, guild.id, ctx.author.id)
        is_owner_couple = await is_owner_couple_record(self.bot, couple)
        card = build_couple_bank_v2_card(
            guild,
            ctx.author,
            "deposit" if norm_action == "deposit" else "withdraw",
            moved,
            detail,
            is_owner_couple=is_owner_couple,
            ring=couple.ring,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx, card, action="Gửi biên lai ngân hàng chung"
        )

    @hybrid("MARRIAGE", aliases=["nha", "marriage"])
    @app_commands.choices(
        action=[
            app_commands.Choice(name="🏠 Xem thông tin nhà (view)", value="view"),
            app_commands.Choice(name="⬆️ Nâng cấp bậc nhà (upgrade)", value="upgrade"),
        ]
    )
    @app_commands.describe(
        action="Chọn xem thông tin (view) hoặc nâng cấp nhà (upgrade)"
    )
    async def home(self, ctx: commands.Context, action: str = "view") -> None:
        """Xem thông tin hoặc nâng cấp tổ ấm chung của cặp đôi."""
        norm_action = action.strip().lower()
        if norm_action not in ("view", "upgrade"):
            raise Problem.from_key("marriage.err.unknown_op")
        await self.house(ctx, norm_action)

    async def house(self, ctx: commands.Context, action: str, amount: int = 0) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        notice: str | None = None
        if action != "view":
            wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
            existing = (
                await self.bot.db.find(CoupleData, guild.id, wallet.couple)
                if wallet.couple
                else None
            )
            owner_privilege = (
                await is_owner_couple_record(self.bot, existing)
                if existing is not None
                else False
            )
            notice = await self.bot.ledger.household(
                guild.id,
                ctx.author.id,
                action,
                amount,
                owner_privilege=owner_privilege,
            )
        couple = await load_couple_for_user(self.bot, guild.id, ctx.author.id)
        is_owner_couple = await is_owner_couple_record(self.bot, couple)
        if notice is None and is_bot_owner_id(ctx.author.id, bot=self.bot):
            notice = "Dạ papa, tổ ấm của papa luôn rực rỡ nhất server ạ! ✨"
        cert_file = await build_marriage_certificate_file(
            guild, couple, is_owner_couple=is_owner_couple, lang=lang
        )
        view = HomeV2View(
            self.bot,
            guild,
            ctx.author,
            couple,
            notice=notice,
            has_certificate=cert_file is not None,
            is_owner_couple=is_owner_couple,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(
            ctx,
            view,
            files=[cert_file] if cert_file is not None else None,
            action="Gửi thẻ tổ ấm cặp đôi",
        )

    @hybrid("MARRIAGE")
    async def divorce(self, ctx: commands.Context) -> None:
        """Xem mức chia tài sản và xác nhận chấm dứt hôn nhân."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        if not wallet.couple:
            raise Problem.from_key("marriage.err.single")
        couple = await load_couple_for_user(self.bot, guild.id, ctx.author.id)
        is_owner_couple = await is_owner_couple_record(self.bot, couple)
        view = DivorceV2View(
            self.bot,
            guild,
            ctx.author,
            couple,
            is_owner_couple=is_owner_couple,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, view, action="Gửi thẻ xác nhận ly hôn")


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Marriage(bot))
