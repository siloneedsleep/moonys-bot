from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import discord
import regex
from discord import app_commands
from discord.ext import commands

from bot.cogs.autoresponder import (
    is_command_message,
    matches_rule_text,
    render_autoresponder_text,
)
from bot.database.models import TrollRule
from bot.ui.troll_v2 import TrollPanelView
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, sanitize_url
from bot.utils.checks import (
    MoonCog,
    guild_of,
    is_bot_owner_id,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, api
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.mention_helper import extract_discord_mentions

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

MRAID_COUNTDOWN_SECONDS = 10
MRAID_STEP_SECONDS = 5.0
MRAID_ALERT_COLOR = 0xE74C3C
MRAID_BOOM_COLOR = 0xFF6B8B
MRAID_ALERT_TITLE = "🚨 CẢNH BÁO KHẨN CẤP CẤP ĐỘ ĐỎ — PHÁT HIỆN TÍN HIỆU LẠ!"
MRAID_BOOM_TITLE = "💥 BÙM!! Xong phim rồi nha!"
MRAID_BOOM_CAPTION = "vỡn tí làm gì căng v mấy ní"
MRAID_BOOM_GIF_URL = (
    "https://gifdb.com/images/high/megumin-showing-how-powerful-explosion-magic-is-z74mp3w9y5ep6q2c.gif"
)


def build_mraid_warning_embed(
    guild_name: str,
    remaining_seconds: int,
    end_ts: int,
) -> discord.Embed:
    safe_guild = discord.utils.escape_markdown(guild_name or "Moonys")
    desc = (
        f"🛰️ **Radar hệ thống vừa ghi nhận tín hiệu đặc biệt:**\n"
        f"**Ngài Putin** đang trên đường **\"ghé thăm\" trực tiếp** máy chủ **{safe_guild}**!\n\n"
        f"⏳ **Hệ thống phòng thủ đang đếm ngược chuẩn bị đón tiếp:** `<t:{end_ts}:R>`\n"
        f"🧨 **Còn lại:** **`{max(0, remaining_seconds)} giây`** — *mọi người đứng yên đừng manh động!!*"
    )
    embed = discord.Embed(
        title=MRAID_ALERT_TITLE,
        description=desc,
        color=MRAID_ALERT_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text="Moonys Defense Alert System • Khẩn cấp")
    return embed


def build_mraid_boom_embed() -> discord.Embed:
    embed = discord.Embed(
        title=MRAID_BOOM_TITLE,
        description=MRAID_BOOM_CAPTION,
        color=MRAID_BOOM_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_image(url=MRAID_BOOM_GIF_URL)
    embed.set_footer(text="Moonys Prank System ✦")
    return embed


def _render_troll_stub(
    rule: TrollRule,
    message: discord.Message,
    *,
    bot: discord.Client | None = None,
) -> str:
    return render_autoresponder_text(rule.response_text, message, bot=bot)


def build_troll_embed(
    rule: TrollRule,
    message: discord.Message,
    *,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> discord.Embed:
    description = _render_troll_stub(rule, message, bot=bot)[:4096]
    title = (
        render_autoresponder_text(rule.embed_title, message, bot=bot)[:256]
        if rule.embed_title
        else None
    )
    embed = discord.Embed(
        title=title,
        description=description,
        color=MRAID_BOOM_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    img_url = sanitize_url(rule.embed_image_url)
    if img_url:
        embed.set_image(url=img_url)
    embed.set_footer(text=t(lang, "embed.footer"))
    return embed


def _troll_group(callback: Callable[..., Any]) -> commands.HybridGroup[Any, Any, Any]:
    return commands.hybrid_group(
        name="troll",
        description="Bảng điều khiển hệ thống Troll & mraid dành riêng cho Owner.",
        invoke_without_command=True,
    )(app_commands.guild_only()(callback))


def _troll_sub(
    group: commands.HybridGroup[Any, Any, Any],
    *,
    name: str,
    description: str,
) -> Callable[[Callable[..., Any]], commands.HybridCommand[Any, Any, Any]]:
    def decorate(callback: Callable[..., Any]) -> commands.HybridCommand[Any, Any, Any]:
        return group.command(name=name, description=description)(
            app_commands.guild_only()(callback)
        )

    return decorate


class Troll(MoonCog):
    """Hệ thống Troll dành riêng cho Owner Server & Owner BOT (`papa`)."""

    def __init__(
        self,
        bot: Moonys,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(bot)
        self.clock = clock
        self.sleep_fn = sleep_fn
        self.raid_step_seconds: float = MRAID_STEP_SECONDS
        self._rules_cache: dict[int, list[TrollRule]] = {}
        self._regex_cache: dict[tuple[int, str, str], regex.Pattern[str] | None] = {}
        self._cooldowns: dict[tuple[int, int, str], float] = {}
        self._active_raid_channels: set[int] = set()

    def _compile_guild_regexes(
        self, guild_id: int, rules: list[TrollRule]
    ) -> None:
        for key in [k for k in self._regex_cache if k[0] == guild_id]:
            self._regex_cache.pop(key, None)
        for rule in rules:
            if rule.match_mode != "regex":
                continue
            cache_key = (guild_id, rule.rule_id, rule.trigger)
            try:
                self._regex_cache[cache_key] = regex.compile(
                    rule.trigger, regex.IGNORECASE
                )
            except regex.error:
                self._regex_cache[cache_key] = None

    async def get_rules(self, guild_id: int) -> list[TrollRule]:
        cached = self._rules_cache.get(guild_id)
        if cached is not None:
            return cached
        loaded = await self.bot.db.troll_rules(guild_id)
        self._rules_cache[guild_id] = loaded
        self._compile_guild_regexes(guild_id, loaded)
        return loaded

    async def refresh_cache(
        self, guild_id: int, rules: list[TrollRule] | None = None
    ) -> list[TrollRule]:
        latest = (
            list(rules)
            if rules is not None
            else await self.bot.db.troll_rules(guild_id)
        )
        self._rules_cache[guild_id] = latest
        self._compile_guild_regexes(guild_id, latest)
        return latest

    async def save_rule(self, rule: TrollRule) -> list[TrollRule]:
        updated = await self.bot.db.save_troll_rule(rule)
        return await self.refresh_cache(rule.guild_id, updated)

    async def delete_rule(
        self, guild_id: int, rule_id: str
    ) -> tuple[bool, list[TrollRule]]:
        deleted, updated = await self.bot.db.delete_troll_rule(guild_id, rule_id)
        refreshed = await self.refresh_cache(guild_id, updated)
        stale_cd = [
            key
            for key in self._cooldowns
            if key[0] == guild_id and key[2] == rule_id.strip().lower()
        ]
        for key in stale_cd:
            self._cooldowns.pop(key, None)
        return deleted, refreshed

    def _prune_cooldowns(self, now: float) -> None:
        if len(self._cooldowns) <= 4096:
            return
        cutoff = now - 86400.0
        for key in [k for k, ts in self._cooldowns.items() if ts < cutoff]:
            self._cooldowns.pop(key, None)

    @staticmethod
    async def _delete_invoking_message(ctx: commands.Context[Any]) -> None:
        if ctx.interaction is not None:
            return
        msg = getattr(ctx, "message", None)
        if msg is None:
            return
        try:
            await msg.delete()
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

    async def launch_raid_prank(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        *,
        actor_id: int | None = None,
    ) -> discord.Message | None:
        channel_id = int(getattr(channel, "id", 0) or 0)
        if channel_id in self._active_raid_channels:
            raise Problem.from_key("troll.raid.already_running")
        self._active_raid_channels.add(channel_id)
        try:
            end_ts = int(time.time()) + MRAID_COUNTDOWN_SECONDS
            alert_embed = build_mraid_warning_embed(
                guild.name, MRAID_COUNTDOWN_SECONDS, end_ts
            )
            try:
                sent_msg = await channel.send(
                    embed=alert_embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                log.warning(
                    "Không thể gửi kèo mraid tại kênh %s (server %s, actor=%s): %s",
                    channel_id,
                    guild.id,
                    actor_id,
                    exc,
                )
                return None

            step = max(0.0, float(self.raid_step_seconds))
            if step > 0:
                await self.sleep_fn(step)
            mid_embed = build_mraid_warning_embed(guild.name, 5, end_ts)
            try:
                await sent_msg.edit(
                    embed=mid_embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

            if step > 0:
                await self.sleep_fn(step)
            boom_embed = build_mraid_boom_embed()
            try:
                await sent_msg.edit(
                    embed=boom_embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.NotFound:
                try:
                    sent_msg = await channel.send(
                        embed=boom_embed,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    return None
            except (discord.Forbidden, discord.HTTPException):
                pass
            return sent_msg
        finally:
            self._active_raid_channels.discard(channel_id)

    async def _open_dashboard(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        rules = await self.get_rules(guild.id)

        if ctx.interaction is not None:
            await api(
                "Mở bảng điều khiển Troll",
                ctx.interaction.response.defer(ephemeral=True, thinking=True),
            )
            view = TrollPanelView(
                self.bot,
                self,
                guild,
                rules,
                author_id=ctx.author.id,
                lang=lang,
            )
            sent_slash = await api(
                "Hiển thị bảng điều khiển Troll",
                ctx.interaction.edit_original_response(view=view),
            )
            view.message = sent_slash
            return

        view = TrollPanelView(
            self.bot,
            self,
            guild,
            rules,
            author_id=ctx.author.id,
            lang=lang,
        )
        sent_prefix = await api(
            "Hiển thị bảng điều khiển Troll",
            ctx.send(view=view),
        )
        view.message = sent_prefix

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        content = message.content
        if not content or not content.strip():
            return
        if is_command_message(self.bot, message):
            return

        guild = message.guild
        cached_cfg = self.bot.db._config.get(guild.id)
        if cached_cfg is not None and cached_cfg.trap == message.channel.id:
            return

        rules = await self.get_rules(guild.id)
        if not rules:
            return

        matched: TrollRule | None = None
        for rule in rules:
            if not rule.enabled:
                continue
            if (
                rule.target_user_id is not None
                and message.author.id != rule.target_user_id
            ):
                continue
            if matches_rule_text(
                guild_id=rule.guild_id,
                rule_id=rule.rule_id,
                trigger=rule.trigger,
                match_mode=rule.match_mode,
                content=content,
                regex_cache=self._regex_cache,
            ):
                matched = rule
                break

        if matched is None:
            return

        now = self.clock()
        cd_key = (guild.id, message.channel.id, matched.rule_id)
        if matched.cooldown_seconds > 0:
            last_used = self._cooldowns.get(cd_key)
            if last_used is not None and (now - last_used) < matched.cooldown_seconds:
                return
        self._cooldowns[cd_key] = now
        self._prune_cooldowns(now)

        trigger_deleted = False
        if matched.delete_trigger:
            try:
                await message.delete()
                trigger_deleted = True
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                trigger_deleted = False

        lang = cached_cfg.language if cached_cfg is not None else DEFAULT_LANGUAGE
        allowed_mentions = discord.AllowedMentions(
            users=True,
            roles=True,
            everyone=False,
            replied_user=not trigger_deleted,
        )
        send_kwargs: dict[str, Any] = {"allowed_mentions": allowed_mentions}
        if matched.use_embed:
            embed = build_troll_embed(matched, message, lang=lang, bot=self.bot)
            rendered_source = "\n".join(
                part
                for part in (embed.description, embed.title)
                if isinstance(part, str) and part
            )
            extracted_mentions = extract_discord_mentions(rendered_source)
            send_kwargs["content"] = (
                " ".join(extracted_mentions) if extracted_mentions else None
            )
            send_kwargs["embed"] = embed
        else:
            rendered = render_autoresponder_text(
                matched.response_text, message, bot=self.bot
            )[:2000]
            if not rendered.strip():
                return
            send_kwargs["content"] = rendered

        try:
            if not trigger_deleted:
                try:
                    await message.reply(**send_kwargs, mention_author=True)
                    return
                except discord.HTTPException:
                    pass
            await message.channel.send(**send_kwargs)
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning(
                "Không thể gửi Troll Rule %s tại kênh %s (server %s): %s",
                matched.rule_id,
                message.channel.id,
                guild.id,
                exc,
            )

    @commands.command(name="raid")
    @commands.guild_only()
    @is_guild_owner()
    async def raid_prank(
        self,
        ctx: commands.Context[Any],
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Kích hoạt kèo troll đếm ngược Putin 10 giây -> Bùm Anime GIF (Owner-only)."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        target_channel: discord.abc.Messageable = channel or ctx.channel
        await self._delete_invoking_message(ctx)
        await self.launch_raid_prank(guild, target_channel, actor_id=ctx.author.id)

    @_troll_group
    @is_guild_owner()
    async def troll(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng điều khiển hệ thống Troll & mraid dành riêng cho Owner."""
        await self._open_dashboard(ctx)

    @_troll_sub(
        troll,
        name="panel",
        description="Mở bảng quản lý Troll Rule & nút kích hoạt mraid (Components V2).",
    )
    @is_guild_owner()
    async def troll_panel(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng quản lý Troll Rule & mraid (Components V2)."""
        await self._open_dashboard(ctx)

    @_troll_sub(
        troll,
        name="raid",
        description="Thả kèo troll cảnh báo Putin đếm ngược 10 giây -> Bùm Anime GIF.",
    )
    @app_commands.describe(channel="Kênh thả kèo troll (mặc định: kênh hiện tại)")
    @is_guild_owner()
    async def troll_raid(
        self,
        ctx: commands.Context[Any],
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Chạy kèo troll đếm ngược Putin -> Bùm Anime GIF bí mật."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        target_channel: discord.abc.Messageable = channel or ctx.channel

        if ctx.interaction is not None:
            if not ctx.interaction.response.is_done():
                await ctx.interaction.response.defer(ephemeral=True)
            is_papa = is_bot_owner_id(ctx.author.id, bot=self.bot)
            confirm_key = "troll.raid.launched_papa" if is_papa else "troll.raid.launched"
            await ComponentV2Factory.send_v2(
                ctx,
                ComponentV2Factory.build_card(
                    title=t(lang, "troll.panel.title"),
                    sections=[t(lang, confirm_key)],
                    accent_color=V2Palette.SUCCESS,
                    lang=lang,
                ),
                private=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.launch_raid_prank(guild, target_channel, actor_id=ctx.author.id)
            return

        await self._delete_invoking_message(ctx)
        await self.launch_raid_prank(guild, target_channel, actor_id=ctx.author.id)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Troll(bot))
