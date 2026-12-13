from __future__ import annotations

import logging
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
import regex
from discord.ext import commands

from bot.cogs.giveaway import parse_hex_color
from bot.database.models import AutoResponderRule
from bot.ui.autoresponder_v2 import AutoResponderPanelView
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import api
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t
from bot.utils.mention_helper import extract_discord_mentions, resolve_guild_mentions

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

COMPACT_PREFIX = "m"


def is_command_message(bot: Moonys, message: discord.Message) -> bool:
    content = message.content.strip()
    if not content:
        return False
    lowered = content.lower()
    if bot.user is not None:
        uid = bot.user.id
        if lowered.startswith((f"<@{uid}>", f"<@!{uid}>")):
            return True
    explicit = bot.settings.prefix.lower()
    for pfx in (explicit, "m!"):
        if pfx and lowered.startswith(pfx):
            return True
    if lowered.startswith(COMPACT_PREFIX):
        remainder = lowered[len(COMPACT_PREFIX) :].lstrip()
        if remainder:
            first_word = remainder.split(None, 1)[0]
            if first_word in bot.all_commands:
                return True
    return False


def matches_rule_text(
    *,
    guild_id: int,
    rule_id: str,
    trigger: str,
    match_mode: str,
    content: str,
    regex_cache: dict[tuple[int, str, str], regex.Pattern[str] | None],
) -> bool:
    if not trigger:
        return False
    if match_mode == "exact":
        return content.strip().casefold() == trigger.casefold()
    if match_mode == "contains":
        return trigger.casefold() in content.casefold()
    if match_mode == "startswith":
        return content.strip().casefold().startswith(trigger.casefold())
    if match_mode == "regex":
        cache_key = (guild_id, rule_id, trigger)
        pattern = regex_cache.get(cache_key)
        if pattern is None and cache_key not in regex_cache:
            try:
                pattern = regex.compile(trigger, regex.IGNORECASE)
            except regex.error:
                pattern = None
            regex_cache[cache_key] = pattern
        if pattern is None:
            return False
        try:
            return pattern.search(content, timeout=0.02) is not None
        except TimeoutError:
            log.warning("Rule regex timed out for rule %s", rule_id)
            return False
    return False
def render_autoresponder_text(
    template: str,
    message: discord.Message,
    *,
    bot: discord.Client | None = None,
) -> str:
    guild = message.guild
    author = message.author
    member_count = (
        str(guild.member_count or len(guild.members)) if guild is not None else "0"
    )
    server_name = guild.name if guild is not None else ""
    channel_mention = f"<#{message.channel.id}>"
    replacements: tuple[tuple[str, str], ...] = (
        ("\\n", "\n"),
        ("{user}", f"<@{author.id}>"),
        ("{username}", author.display_name),
        ("{server}", server_name),
        ("{channel}", channel_mention),
        ("{member_count}", member_count),
    )
    rendered = template
    for token, value in replacements:
        if token in rendered:
            rendered = rendered.replace(token, value)
    rendered = resolve_guild_mentions(guild, rendered)
    return resolve_emoji_shortcodes(rendered, guild, bot=bot)


def build_autoresponder_embed(
    rule: AutoResponderRule,
    message: discord.Message,
    *,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> discord.Embed:
    description = render_autoresponder_text(rule.response_text, message, bot=bot)[:4096]
    title = (
        render_autoresponder_text(rule.embed_title, message, bot=bot)[:256]
        if rule.embed_title
        else None
    )
    color = parse_hex_color(rule.embed_color, 0xC8B6FF)
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    if rule.embed_image_url and rule.embed_image_url.lower().startswith(
        ("https://", "http://")
    ):
        embed.set_image(url=rule.embed_image_url)
    embed.set_footer(text=t(lang, "embed.footer"))
    return embed


class AutoResponder(MoonCog):
    def __init__(
        self,
        bot: Moonys,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        super().__init__(bot)
        self.clock = clock
        self._rules_cache: dict[int, list[AutoResponderRule]] = {}
        self._regex_cache: dict[tuple[int, str, str], regex.Pattern[str] | None] = {}
        self._cooldowns: dict[tuple[int, int, str], float] = {}

    def _compile_guild_regexes(
        self, guild_id: int, rules: list[AutoResponderRule]
    ) -> None:
        stale_keys = [k for k in self._regex_cache if k[0] == guild_id]
        for key in stale_keys:
            self._regex_cache.pop(key, None)
        for rule in rules:
            if rule.match_mode != "regex":
                continue
            cache_key = (guild_id, rule.rule_id, rule.trigger)
            try:
                self._regex_cache[cache_key] = regex.compile(rule.trigger, regex.IGNORECASE)
            except regex.error:
                self._regex_cache[cache_key] = None

    async def get_rules(self, guild_id: int) -> list[AutoResponderRule]:
        cached = self._rules_cache.get(guild_id)
        if cached is not None:
            return cached
        loaded = await self.bot.db.autoresponder_rules(guild_id)
        self._rules_cache[guild_id] = loaded
        self._compile_guild_regexes(guild_id, loaded)
        return loaded

    async def refresh_cache(
        self, guild_id: int, rules: list[AutoResponderRule] | None = None
    ) -> list[AutoResponderRule]:
        latest = (
            list(rules)
            if rules is not None
            else await self.bot.db.autoresponder_rules(guild_id)
        )
        self._rules_cache[guild_id] = latest
        self._compile_guild_regexes(guild_id, latest)
        return latest

    async def save_rule(self, rule: AutoResponderRule) -> list[AutoResponderRule]:
        updated = await self.bot.db.save_autoresponder_rule(rule)
        return await self.refresh_cache(rule.guild_id, updated)

    async def delete_rule(
        self, guild_id: int, rule_id: str
    ) -> tuple[bool, list[AutoResponderRule]]:
        deleted, updated = await self.bot.db.delete_autoresponder_rule(
            guild_id, rule_id
        )
        refreshed = await self.refresh_cache(guild_id, updated)
        stale_cd = [
            key
            for key in self._cooldowns
            if key[0] == guild_id and key[2] == rule_id.strip().lower()
        ]
        for key in stale_cd:
            self._cooldowns.pop(key, None)
        return deleted, refreshed

    def _is_command_invocation(self, message: discord.Message) -> bool:
        return is_command_message(self.bot, message)

    def _matches_rule(self, rule: AutoResponderRule, content: str) -> bool:
        return matches_rule_text(
            guild_id=rule.guild_id,
            rule_id=rule.rule_id,
            trigger=rule.trigger,
            match_mode=rule.match_mode,
            content=content,
            regex_cache=self._regex_cache,
        )

    def _prune_cooldowns(self, now: float) -> None:
        if len(self._cooldowns) <= 4096:
            return
        cutoff = now - 86400.0
        stale = [k for k, ts in self._cooldowns.items() if ts < cutoff]
        for key in stale:
            self._cooldowns.pop(key, None)
        overflow = len(self._cooldowns) - 4096
        if overflow > 0:
            for key in sorted(self._cooldowns, key=self._cooldowns.__getitem__)[:overflow]:
                self._cooldowns.pop(key, None)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            if guild.id not in self._rules_cache:
                try:
                    await self.get_rules(guild.id)
                except Exception as exc:  # noqa: BLE001
                    log.warning(
                        "Không thể tải cache Autoresponder cho server %s: %s",
                        guild.id,
                        exc,
                    )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        content = message.content
        if not content or not content.strip():
            return
        if self._is_command_invocation(message):
            return

        guild = message.guild
        cached_cfg = self.bot.db._config.get(guild.id)
        if cached_cfg is not None and cached_cfg.trap == message.channel.id:
            return

        rules = await self.get_rules(guild.id)
        if not rules:
            return

        matched: AutoResponderRule | None = None
        for rule in rules:
            if not rule.enabled:
                continue
            if (
                rule.allowed_channel_ids
                and message.channel.id not in rule.allowed_channel_ids
            ):
                continue
            if self._matches_rule(rule, content):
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
            replied_user=matched.reply_to_message,
        )
        send_kwargs: dict[str, Any] = {
            "allowed_mentions": allowed_mentions,
        }
        if matched.use_embed:
            embed = build_autoresponder_embed(
                matched, message, lang=lang, bot=self.bot
            )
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
            if matched.reply_to_message and not trigger_deleted:
                try:
                    await message.reply(
                        **send_kwargs, mention_author=matched.reply_to_message
                    )
                except discord.HTTPException:
                    await message.channel.send(**send_kwargs)
            else:
                await message.channel.send(**send_kwargs)
        except (discord.Forbidden, discord.HTTPException) as exc:
            log.warning(
                "Không thể gửi Autoresponder %s tại kênh %s (server %s): %s",
                matched.rule_id,
                message.channel.id,
                guild.id,
                exc,
            )

    @hybrid(name="autores", aliases=["ar", "autoresponder", "autoreply"])
    @is_guild_owner()
    async def autores_panel(self, ctx: commands.Context[Any]) -> None:
        """Mở bảng điều khiển Autoresponder (Components V2) cho Owner Server."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        lang = await guild_lang(self.bot, guild.id)
        rules = await self.get_rules(guild.id)

        if ctx.interaction is not None:
            await api(
                "Mở bảng điều khiển Autoresponder",
                ctx.interaction.response.defer(ephemeral=True, thinking=True),
            )
            view = AutoResponderPanelView(self.bot, self, guild, rules, lang=lang)
            sent_slash = await api(
                "Hiển thị bảng điều khiển Autoresponder",
                ctx.interaction.edit_original_response(view=view),
            )
            view.message = sent_slash
            return

        view = AutoResponderPanelView(self.bot, self, guild, rules, lang=lang)
        sent_prefix = await api(
            "Hiển thị bảng điều khiển Autoresponder",
            ctx.send(view=view),
        )
        view.message = sent_prefix


async def setup(bot: Moonys) -> None:
    await bot.add_cog(AutoResponder(bot))
