from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from bot.database.models import UserEconomy, UserLevelData
from bot.economy.config import xp_needed_for_level
from bot.economy.engine import format_mooncoin_balance
from bot.services.leveling import calculate_level_progress
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    render_progress_bar,
    user_avatar_url,
)
from bot.utils.checks import MoonCog, guild_of, hybrid
from bot.utils.debt_guard import is_user_in_debt
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

MINIAPP_BASE_URL = "https://siloneedsleep.xyz/moonys"


async def _try_create_voice_activity_url(
    bot: Moonys,
    guild: discord.Guild,
    author: discord.abc.User,
) -> str | None:
    if not isinstance(author, discord.Member):
        return None
    voice_state = getattr(author, "voice", None)
    voice_channel = getattr(voice_state, "channel", None)
    if voice_channel is None or not callable(getattr(voice_channel, "create_invite", None)):
        return None

    me = guild.me
    if me is None:
        return None
    perms_fn = getattr(voice_channel, "permissions_for", None)
    if not callable(perms_fn) or not perms_fn(me).create_instant_invite:
        return None

    app_id = bot.application_id or (bot.user.id if bot.user is not None else None)
    if not isinstance(app_id, int) or app_id <= 0:
        return None

    try:
        invite = await voice_channel.create_invite(
            max_age=3600,
            target_type=discord.InviteTarget.embedded_application,
            target_application_id=app_id,
            reason="Khởi chạy Moonys Mini App trong kênh thoại",
        )
    except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
        return None

    url = getattr(invite, "url", None)
    return str(url).strip() if isinstance(url, str) and url.strip() else None


class MiniApp(MoonCog):
    @hybrid(name="miniapp", aliases=["app", "activity", "web"])
    async def miniapp(self, ctx: commands.Context[Any]) -> None:
        """Mở Moonys Mini App & Web Hub trực tiếp trên trình duyệt hoặc kênh thoại Discord."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        author = ctx.author

        wallet = await self.bot.db.get(UserEconomy, guild.id, author.id)
        lvl_record = await self.bot.db.find(UserLevelData, guild.id, author.id)

        level = max(1, int(wallet.level))
        cur_xp = max(0, int(wallet.xp))
        req_xp = xp_needed_for_level(level)
        if lvl_record is not None:
            derived_lvl, derived_cur, derived_req = calculate_level_progress(lvl_record.xp)
            if derived_lvl > level:
                level, cur_xp, req_xp = derived_lvl, derived_cur, derived_req

        xp_bar = render_progress_bar(cur_xp, req_xp, width=10)
        balance_str = format_mooncoin_balance(wallet.wallet, wallet.infinite_balance)
        in_debt = is_user_in_debt(wallet)

        status_line = (
            t(
                lang,
                "miniapp.debt_status_debt",
                debt=f"{abs(wallet.wallet):,}",
            )
            if in_debt
            else t(lang, "miniapp.debt_status_ok")
        )

        voice_invite_url = await _try_create_voice_activity_url(self.bot, guild, author)
        voice_hint = (
            t(lang, "miniapp.voice_ready")
            if voice_invite_url
            else t(lang, "miniapp.voice_tip")
        )

        summary_section = t(
            lang,
            "miniapp.body",
            user=author.mention,
            balance=balance_str,
            bank=f"{wallet.bank:,}",
            level=level,
            xp=f"{cur_xp:,}",
            xp_req=f"{req_xp:,}",
            xp_bar=xp_bar,
            debt_status=status_line,
            voice_hint=voice_hint,
        )

        buttons: list[discord.ui.Button[Any]] = []
        if voice_invite_url:
            buttons.append(
                discord.ui.Button(
                    style=discord.ButtonStyle.link,
                    label=t(lang, "miniapp.btn_voice"),
                    url=voice_invite_url,
                )
            )
        buttons.append(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=t(lang, "miniapp.btn_web"),
                url=MINIAPP_BASE_URL,
            )
        )
        buttons.append(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label=t(lang, "miniapp.btn_profile"),
                url=f"{MINIAPP_BASE_URL}/u/{author.id}",
            )
        )

        view = ComponentV2Factory.build_card(
            title=t(lang, "miniapp.title"),
            emoji="🌙",
            subtitle=t(lang, "miniapp.subtitle"),
            sections=[summary_section],
            thumbnail_url=user_avatar_url(author),
            action_rows=[discord.ui.ActionRow(*buttons)],
            accent_color=V2Palette.BRAND,
            footer_text=author.display_name,
            brand=guild.name,
            lang=lang,
        )

        await ComponentV2Factory.send_v2(
            ctx,
            view,
            allowed_mentions=discord.AllowedMentions.none(),
            action="Gửi thẻ khởi chạy Moonys Mini App",
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(MiniApp(bot))
