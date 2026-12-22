from __future__ import annotations

import asyncio
import io
import logging
import random
import re
import time
from typing import Any, Literal

import discord
from discord.ext import commands, tasks

from bot.config import ALLOWED_GUILD_ID, DEFAULT_LEVEL_UP_CHANNEL_ID
from bot.database.adapter import get_user_tet_buff
from bot.database.models import LevelingConfig, UserEconomy, UserLevelData
from bot.economy.engine import is_infinite_keyword
from bot.services.leveling import (
    calculate_level_progress,
    eligible_voice_members,
    gain_xp,
    level_for_xp,
    multiplier,
    rank_progress_bar,
    safe_reward_role,
)
from bot.ui.leveling_v2 import LeaderboardView, LevelConfigView
from bot.ui.v2_factory import (
    ComponentV2Factory,
    V2Palette,
    user_avatar_url,
)
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_bot_admin,
    is_guild_owner,
    is_owner_equivalent,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t
from bot.utils.rank_card import render_rank_card
from bot.utils.security_helpers import Locks

log = logging.getLogger(__name__)


class Leveling(MoonCog):
    def __init__(self, bot: Any) -> None:
        super().__init__(bot)
        self._award_locks = Locks()

    async def cog_load(self) -> None:
        self.voice_tick.start()

    async def cog_unload(self) -> None:
        self.voice_tick.cancel()

    def _default_level_up_channel_id(self) -> int:
        settings = getattr(self.bot, "settings", None)
        configured = getattr(settings, "level_up_channel_id", None)
        return (
            int(configured)
            if isinstance(configured, int) and configured > 0
            else DEFAULT_LEVEL_UP_CHANNEL_ID
        )

    async def _resolve_level_up_channel(
        self, guild: discord.Guild, config: LevelingConfig
    ) -> discord.TextChannel | discord.Thread | None:
        target_id = config.level_up_channel_id or self._default_level_up_channel_id()
        channel: Any = guild.get_channel(target_id)
        if channel is None:
            fetch_channel = getattr(guild, "fetch_channel", None)
            if callable(fetch_channel):
                try:
                    channel = await fetch_channel(target_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    return None
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return None
        me = getattr(guild, "me", None)
        if me is not None and hasattr(channel, "permissions_for"):
            perms = channel.permissions_for(me)
            if isinstance(perms, discord.Permissions):
                can_send = (
                    perms.send_messages_in_threads
                    if isinstance(channel, discord.Thread)
                    else perms.send_messages
                )
                if not perms.view_channel or not can_send:
                    return None
        return channel

    async def award(
        self,
        member: discord.Member,
        config: LevelingConfig,
        amount: int,
        *,
        voice: bool = False,
        now: float | None = None,
    ) -> tuple[int, int] | None:
        async with self._award_locks.for_key((member.guild.id, member.id)):
            return await self._award_locked(
                member, config, amount, voice=voice, now=now
            )

    async def _award_locked(
        self,
        member: discord.Member,
        config: LevelingConfig,
        amount: int,
        *,
        voice: bool = False,
        now: float | None = None,
    ) -> tuple[int, int] | None:
        now = time.time() if now is None else now
        guild = member.guild

        async def update(tx: Any) -> tuple[int, int] | None:
            user = await tx.get(UserLevelData, guild.id, member.id)
            if voice:
                bucket = int(now // 60)
                if user.last_voice_bucket >= bucket:
                    return None
                user.last_voice_bucket = bucket
                user.voice_minutes += 1
            else:
                prior = user.total_messages
                user.total_messages += 1
                if prior and now < user.last_message_at + config.message_cooldown_seconds:
                    await tx.put(user)
                    return None
                user.last_message_at = now
            tet_pct = await get_user_tet_buff(tx, guild.id, member.id, "xp_boost", now)
            tet_mult = 1.0 + (tet_pct / 100.0) if tet_pct > 0 else 1.0
            levels = gain_xp(
                user, round(max(0, amount) * multiplier(config, member) * tet_mult)
            )
            await tx.put(user)
            return levels

        result = await self.bot.db.mutate(guild.id, (member.id,), update)
        if result and result[1] > result[0]:
            unlocked = await self.grant_rewards(member, config, result[1])
            if config.announce_level_up:
                channel = await self._resolve_level_up_channel(guild, config)
                if channel is not None:
                    try:
                        mention = f"<@{member.id}>"
                        text = (
                            discord.utils.escape_mentions(config.level_up_template)
                            .replace("{user}", mention)
                            .replace("{level}", str(result[1]))
                        )
                        if mention not in text:
                            text = f"{mention} {text}"
                        roles = ", ".join(role.mention for role in unlocked)
                        details = [text, f"**Level {result[0]} → {result[1]}**"]
                        if roles:
                            details.append(f"🎁 Vai trò mới: {roles}")
                        await ComponentV2Factory.send_v2(
                            channel,
                            ComponentV2Factory.build_card(
                                title="🎉 Lên cấp",
                                sections=details,
                                thumbnail_url=user_avatar_url(member),
                                accent_color=V2Palette.BRAND,
                            ),
                            allowed_mentions=discord.AllowedMentions(
                                users=True,
                                roles=False,
                                everyone=False,
                                replied_user=False,
                            ),
                        )
                    except (discord.HTTPException, Problem):
                        log.warning("Could not announce level-up for %s", member.id)
        return result

    async def grant_rewards(self, member: discord.Member, config: LevelingConfig, level: int) -> list[discord.Role]:
        eligible = [(threshold, role) for threshold, role_id in config.role_rewards.items()
                    if threshold <= level and (role := member.guild.get_role(role_id)) is not None
                    and safe_reward_role(role, member.guild)]
        if eligible and not config.stack_role_rewards:
            eligible = [max(eligible, key=lambda item: item[0])]
        desired = {role for _, role in eligible}
        old = {role for role in member.roles if role.id in config.role_rewards.values() and safe_reward_role(role, member.guild)}
        added = list(desired - old)
        try:
            if added:
                await member.add_roles(*added, reason="Moonys leveling reward")
            if old - desired:
                await member.remove_roles(*(old - desired), reason="Moonys leveling reward")
        except discord.HTTPException:
            log.warning("Could not sync level roles for %s", member.id)
            return []
        return added

    async def sync_current_rewards(self, member: discord.Member, config: LevelingConfig) -> None:
        async with self._award_locks.for_key((member.guild.id, member.id)):
            user = await self.bot.db.get(UserLevelData, member.guild.id, member.id)
            effective_level = 10_000 if user.infinite_exp else level_for_xp(user.xp)
            await self.grant_rewards(member, config, effective_level)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not message.guild or message.guild.id != ALLOWED_GUILD_ID or not isinstance(message.author, discord.Member) or message.author.bot:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if not message.content.strip() or message.content.startswith(("/", self.bot.settings.prefix)):
            return
        if (await self.bot.get_context(message)).valid:
            return
        config = await self.bot.db.get(LevelingConfig, message.guild.id)
        if not config.enabled or not config.chat_enabled or message.channel.id in config.ignored_channel_ids or getattr(message.channel, "parent_id", None) in config.ignored_channel_ids:
            return
        if any(role.id in config.ignored_role_ids for role in message.author.roles):
            return
        low = max(0, min(config.xp_per_message_min, config.xp_per_message_max))
        high = max(low, config.xp_per_message_max)
        await self.award(message.author, config, random.randint(low, high))

    @tasks.loop(minutes=1)
    async def voice_tick(self) -> None:
        for guild in self.bot.guilds:
            if guild.id != ALLOWED_GUILD_ID:
                continue
            try:
                config = await self.bot.db.get(LevelingConfig, guild.id)
            except Exception:
                log.exception("Could not load leveling configuration for guild %s", guild.id)
                continue
            if config.enabled and config.voice_enabled:
                for channel in guild.voice_channels:
                    for member in eligible_voice_members(channel, guild, config):
                        try:
                            await self.award(member, config, config.voice_xp_per_minute, voice=True)
                            kitchen_cog = self.bot.get_cog("TetKitchen")
                            if kitchen_cog is not None and hasattr(
                                kitchen_cog, "maybe_drop_activity_ingredient"
                            ):
                                await kitchen_cog.maybe_drop_activity_ingredient(
                                    guild.id, member.id
                                )
                        except Exception:
                            log.exception("Could not award voice XP to member %s", member.id)
                            continue

    @voice_tick.before_loop
    async def before_voice(self) -> None:
        await self.bot.wait_until_ready()

    @hybrid("UTILITY", aliases=["level", "lvl", "xp"])
    async def rank(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        """Xem cấp độ và tiến độ của thành viên."""
        guild = guild_of(ctx)
        member = member or guild.get_member(ctx.author.id)
        if member is None:
            return
        user = await self.bot.db.get(UserLevelData, guild.id, member.id)
        rows = await self.bot.db.ranked(UserLevelData, guild.id, None)
        for row in rows:
            uid = int(row.get("id", 0) or 0)
            if uid > 0 and await is_owner_equivalent(self.bot, guild, uid):
                row["infinite_exp"] = True
        rows.sort(
            key=lambda row: (bool(row.get("infinite_exp")), row.get("xp", 0)),
            reverse=True,
        )
        rank = next((i for i, row in enumerate(rows, 1) if row.get("id") == member.id), len(rows) + 1)
        is_owner = await is_owner_equivalent(self.bot, guild, member)
        is_inf_exp = bool(user.infinite_exp or is_owner)
        user.level, current, needed = calculate_level_progress(user.xp)
        lang = await guild_lang(self.bot, guild.id)
        get_tet = getattr(self.bot.db, "get_tet_config", None)
        tet_cfg = await get_tet(guild.id) if callable(get_tet) else None
        use_tet = bool(getattr(tet_cfg, "tet_theme_enabled", False))
        get_winter = getattr(self.bot.db, "get_winter_config", None)
        winter_cfg = await get_winter(guild.id) if callable(get_winter) else None
        use_winter = bool(getattr(winter_cfg, "winter_theme_enabled", False))
        seasonal_theme: Literal["none", "winter", "tet"] = (
            "tet" if use_tet else ("winter" if use_winter else "none")
        )
        card_accent = (
            V2Palette.TET_RED
            if use_tet
            else (V2Palette.WINTER if use_winter else V2Palette.BRAND)
        )
        get_u_winter = getattr(self.bot.db, "get_user_winter_data", None)
        u_winter = (
            await get_u_winter(guild.id, member.id)
            if callable(get_u_winter)
            else None
        )
        has_vip_frost = bool(getattr(u_winter, "vip_frost_frame", False))
        level_display: int | str = "∞" if is_inf_exp else user.level
        xp_line = (
            f"{rank_progress_bar(1, 1)} ∞ / ∞ EXP"
            if is_inf_exp
            else f"{rank_progress_bar(current, needed)} {current:,}/{needed:,} XP"
        )
        view = ComponentV2Factory.build_card(title=t(lang, "rank.title"), sections=[
            f"**{discord.utils.escape_mentions(member.display_name)}** · #{rank} · {t(lang, 'rank.card_level', level=level_display)}",
            f"{xp_line}\n" + t(lang, "rank.card_activity", messages=f"{user.total_messages:,}", hours=f"{user.voice_minutes / 60:.1f}")],
            thumbnail_url=user_avatar_url(member),
            accent_color=card_accent)
        try:
            avatar = await asyncio.wait_for(member.display_avatar.read(), 5)
        except (OSError, TimeoutError, discord.HTTPException):
            avatar = b""
        try:
            png = await asyncio.to_thread(render_rank_card, member.display_name, avatar, rank, user.level,
                                          current, needed, user.total_messages, user.voice_minutes,
                                          user.card_accent_hex, str(member.status), lang,
                                          booster=getattr(member, "premium_since", None) is not None,
                                          winter_theme=use_winter,
                                          vip_frost_frame=has_vip_frost,
                                          seasonal_theme=seasonal_theme,
                                          infinite_exp=is_inf_exp)
            files = [discord.File(io.BytesIO(png), filename="rank.png")]
            container = view.children[0]
            if isinstance(container, discord.ui.Container):
                container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(media="attachment://rank.png")))
        except Exception:
            log.exception("Could not render rank card for %s; using V2 fallback", member.id)
            files = []
        await ComponentV2Factory.send_v2(ctx, view, files=files, allowed_mentions=discord.AllowedMentions.none())

    @hybrid("UTILITY")
    async def rankcard(self, ctx: commands.Context, color_hex: str) -> None:
        """Đổi màu thẻ cấp độ (#RRGGBB)."""
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color_hex):
            await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="Màu không hợp lệ", sections=["Nhập màu theo dạng #RRGGBB."]))
            return
        guild = guild_of(ctx)
        async def update(tx: Any) -> None:
            user = await tx.get(UserLevelData, guild.id, ctx.author.id)
            user.card_accent_hex = color_hex.upper()
            await tx.put(user)
        await self.bot.db.mutate(guild.id, (ctx.author.id,), update)
        await ComponentV2Factory.send_v2(ctx, ComponentV2Factory.build_card(title="🎨 Đã đổi màu", sections=[color_hex.upper()]))

    @hybrid("UTILITY", aliases=["ranktop", "xptop"])
    async def levels(self, ctx: commands.Context, page: int = 1) -> None:
        """Xem bảng xếp hạng cấp độ của server."""
        guild = guild_of(ctx)
        rows = await self.bot.db.ranked(UserLevelData, guild.id, None)
        for row in rows:
            uid = int(row.get("id", 0) or 0)
            if uid > 0 and await is_owner_equivalent(self.bot, guild, uid):
                row["infinite_exp"] = True
        rows.sort(
            key=lambda row: (bool(row.get("infinite_exp")), row.get("xp", 0)),
            reverse=True,
        )
        await ComponentV2Factory.send_v2(ctx, LeaderboardView(ctx.author.id, guild, rows, page))

    async def _mutate_member_exp(
        self,
        ctx: commands.Context,
        action: Literal["add", "set", "reset"],
        member: discord.Member,
        raw_amount: int | str | None,
    ) -> None:
        guild = guild_of(ctx)
        caller_is_owner = await is_owner_equivalent(self.bot, guild, ctx.author.id)
        target_is_owner = await is_owner_equivalent(self.bot, guild, member.id)
        amount_str = "" if raw_amount is None else str(raw_amount).strip()
        is_inf = action != "reset" and bool(amount_str) and is_infinite_keyword(amount_str)

        if is_inf:
            if not caller_is_owner:
                raise Problem(
                    "❌ Chỉ **Owner BOT** và **Owner Server** mới được cấp hoặc bật chế độ **EXP Vô Cực (`∞`)**!"
                )
            if not target_is_owner:
                raise Problem(
                    "❌ Chế độ **EXP Vô Cực (`∞`)** chỉ dành riêng cho 2 Owner (**Owner BOT** & **Owner Server**)!"
                )
            parsed_amount = 0
        elif action == "reset":
            parsed_amount = 0
        else:
            cleaned = amount_str.replace(",", "").replace("_", "").replace(".", "")
            if not cleaned or not cleaned.isdigit():
                await ComponentV2Factory.send_v2(
                    ctx,
                    ComponentV2Factory.build_card(
                        title="XP không hợp lệ",
                        sections=["Nhập số XP từ 0 đến 1.000.000.000.000 (hoặc `inf` cho Owner)."],
                    ),
                    private=True,
                )
                return
            parsed_amount = int(cleaned)
            if not 0 <= parsed_amount <= 1_000_000_000_000:
                await ComponentV2Factory.send_v2(
                    ctx,
                    ComponentV2Factory.build_card(
                        title="XP không hợp lệ",
                        sections=["Nhập số XP từ 0 đến 1.000.000.000.000."],
                    ),
                    private=True,
                )
                return

        if not caller_is_owner and target_is_owner:
            raise Problem("❌ Quản trị viên không được phép chỉnh sửa EXP của Owner!")

        async with self._award_locks.for_key((guild.id, member.id)):
            async def change(tx: Any) -> tuple[str, str, str, int]:
                user = await tx.get(UserLevelData, guild.id, member.id)
                econ = await tx.get(UserEconomy, guild.id, member.id)
                if not caller_is_owner and (user.infinite_exp or econ.infinite_exp):
                    raise Problem(
                        "❌ Quản trị viên không được phép chỉnh sửa tài khoản đang ở chế độ EXP Vô Cực (`∞`)!"
                    )
                before_label = "∞" if user.infinite_exp else str(level_for_xp(user.xp))
                if is_inf:
                    user.infinite_exp = True
                    econ.infinite_exp = True
                    after_label = "∞"
                    xp_label = "∞ EXP"
                    effective_level = 10_000
                else:
                    user.infinite_exp = False
                    econ.infinite_exp = False
                    if action == "reset":
                        next_xp = 0
                    elif action == "add":
                        next_xp = min(1_000_000_000_000, user.xp + parsed_amount)
                    else:
                        next_xp = parsed_amount
                    user.xp = next_xp
                    user.level = level_for_xp(next_xp)
                    econ.xp = next_xp
                    econ.level = user.level
                    after_label = str(user.level)
                    xp_label = f"{next_xp:,} XP"
                    effective_level = user.level
                await tx.put(user)
                await tx.put(econ)
                return before_label, after_label, xp_label, effective_level

            before_lvl, after_lvl, xp_text, reward_lvl = await self.bot.db.mutate(
                guild.id, (member.id,), change
            )
            config = await self.bot.db.get(LevelingConfig, guild.id)
            await self.grant_rewards(member, config, reward_lvl)

        await ComponentV2Factory.send_v2(
            ctx,
            ComponentV2Factory.build_card(
                title="✅ Đã cập nhật XP",
                sections=[
                    f"{discord.utils.escape_mentions(member.display_name)} · Level {before_lvl} → {after_lvl} · **{xp_text}**"
                ],
                accent_color=V2Palette.GOLD if is_inf else V2Palette.SUCCESS,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @hybrid("UTILITY")
    @is_guild_owner()
    async def leveladmin(
        self,
        ctx: commands.Context,
        action: Literal["add", "set", "reset"],
        member: discord.Member,
        amount: str | None = None,
    ) -> None:
        """Thêm, đặt hoặc đặt lại XP thành viên (hỗ trợ inf cho Owner)."""
        await self._mutate_member_exp(ctx, action, member, amount)

    @hybrid("UTILITY", name="setexp", aliases=["setxp"], with_app_command=False)
    @is_bot_admin()
    async def setexp(
        self,
        ctx: commands.Context,
        member: discord.Member,
        amount: str,
    ) -> None:
        """Đặt EXP cho thành viên (hỗ trợ inf / ∞ dành riêng cho 2 Owner)."""
        await self._mutate_member_exp(ctx, "set", member, amount)

    @hybrid("UTILITY")
    @is_guild_owner()
    async def levelconfig(self, ctx: commands.Context) -> None:
        """Thiết lập cấp độ cho server."""
        guild = guild_of(ctx)
        view = LevelConfigView(self.bot, guild, ctx.author.id, await self.bot.db.get(LevelingConfig, guild.id))
        await ComponentV2Factory.send_v2(ctx, view, private=True)


async def setup(bot: Any) -> None:
    await bot.add_cog(Leveling(bot))
