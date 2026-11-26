from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import GuildConfig
from bot.utils.discord_io import Problem, RankDenied, attempt, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID

if TYPE_CHECKING:
    from bot.main import Moonys
RankTier = Literal["OWNER_BOT", "OWNER_SERVER", "EVENT_MANAGER"]
T = TypeVar("T")


class Handled(commands.CheckFailure):
    pass


async def check_bot_admin(bot: Moonys, user: discord.abc.User) -> bool:
    if await check_bot_owner(bot, user):
        return True
    try:
        config = await bot.db.config(0) if hasattr(bot.db, "config") else None
    except Exception:
        config = None
    admin_ids = getattr(config, "bot_admin_ids", []) if config is not None else []
    return user.id in (admin_ids or [])


async def check_bot_owner(bot: Moonys, user: discord.abc.User) -> bool:
    if user.id == DEFAULT_BOT_OWNER_ID:
        return True
    if bot.settings.owner_id is not None and user.id == bot.settings.owner_id:
        return True
    try:
        return await bot.is_owner(user)
    except (discord.HTTPException, AttributeError, RuntimeError):
        return False


async def check_guild_owner(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> bool:
    if await check_bot_owner(bot, user):
        return True
    return guild is not None and user.id == guild.owner_id


async def check_event_manager(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> bool:
    if await check_guild_owner(bot, guild, user):
        return True
    if guild is None:
        return False
    config = await bot.db.config(guild.id)
    if user.id in config.event_manager_user_ids:
        return True
    member = user if isinstance(user, discord.Member) else guild.get_member(user.id)
    return member is not None and any(
        role.id in config.event_manager_role_ids for role in member.roles
    )


async def require_bot_owner(bot: Moonys, user: discord.abc.User) -> None:
    if not await check_bot_owner(bot, user):
        raise RankDenied("Owner BOT")


async def require_guild_owner(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> None:
    if not await check_guild_owner(bot, guild, user):
        raise RankDenied("Owner Server")


async def require_event_manager(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> None:
    if not await check_event_manager(bot, guild, user):
        raise RankDenied("Event Manager")


def _rank_decorator(tier: RankTier) -> Callable[[T], T]:
    async def prefix_check(ctx: commands.Context[Any]) -> bool:
        bot = cast("Moonys", ctx.bot)
        if tier == "OWNER_BOT":
            await require_bot_owner(bot, ctx.author)
        elif tier == "OWNER_SERVER":
            await require_guild_owner(bot, ctx.guild, ctx.author)
        else:
            await require_event_manager(bot, ctx.guild, ctx.author)
        return True

    async def app_check(interaction: discord.Interaction) -> bool:
        bot = cast("Moonys", interaction.client)
        if tier == "OWNER_BOT":
            await require_bot_owner(bot, interaction.user)
        elif tier == "OWNER_SERVER":
            await require_guild_owner(bot, interaction.guild, interaction.user)
        else:
            await require_event_manager(bot, interaction.guild, interaction.user)
        return True

    def decorate(target: T) -> T:
        if isinstance(target, commands.HybridGroup):
            target.add_check(prefix_check)
            target.extras["rank"] = tier
            if target.app_command is not None:
                target.app_command.extras["rank"] = tier
            return target
        if isinstance(target, commands.HybridCommand):
            target.add_check(prefix_check)
            target.extras["rank"] = tier
            if target.app_command is not None:
                target.app_command.add_check(app_check)
                target.app_command.extras["rank"] = tier
            return target
        if isinstance(target, commands.Command):
            target.add_check(prefix_check)
            target.extras["rank"] = tier
            return target
        if isinstance(target, app_commands.Command):
            target.add_check(app_check)
            target.extras["rank"] = tier
            return target
        # Raw callback decorated before @hybrid / @app_commands.command / @commands.command.
        raw = cast(Any, target)
        raw.__moonys_rank__ = tier
        commands.check(prefix_check)(raw)
        app_commands.check(app_check)(raw)
        return target

    return decorate


def is_bot_admin() -> Callable[[T], T]:
    """Allow bot owner or persisted bot admins."""
    async def prefix_check(ctx: commands.Context[Any]) -> bool:
        bot = cast("Moonys", ctx.bot)
        if not await check_bot_admin(bot, ctx.author):
            raise RankDenied("Bot Admin")
        return True
    async def app_check(interaction: discord.Interaction) -> bool:
        bot = cast("Moonys", interaction.client)
        if not await check_bot_admin(bot, interaction.user):
            raise RankDenied("Bot Admin")
        return True
    def decorate(target: T) -> T:
        if isinstance(target, commands.HybridGroup):
            target.add_check(prefix_check)
            return target
        if isinstance(target, (commands.HybridCommand, commands.Command)):
            target.add_check(prefix_check)
            return target
        if isinstance(target, app_commands.Command):
            target.app_command.add_check(app_check) if hasattr(target, "app_command") else None
            target.add_check(app_check)
            return target
        raw = cast(Any, target)
        commands.check(prefix_check)(raw)
        app_commands.check(app_check)(raw)
        return target
    return decorate

def is_bot_owner() -> Callable[[T], T]:
    """Tier 1 check: allow OWNER_ID from .env or the Discord Application Owner."""
    return _rank_decorator("OWNER_BOT")


def is_guild_owner() -> Callable[[T], T]:
    """Tier 2 check: allow the current server owner or Owner BOT."""
    return _rank_decorator("OWNER_SERVER")


def is_event_manager() -> Callable[[T], T]:
    """Tier 3 check: allow Event Manager roles/users, Server Owner, or Owner BOT."""
    return _rank_decorator("EVENT_MANAGER")


def hybrid(category: str = "", **kwargs: Any) -> Callable[..., commands.HybridCommand]:
    def decorate(callback: Callable[..., Any]) -> commands.HybridCommand:
        extras: dict[str, Any] = {"category": category}
        rank = getattr(callback, "__moonys_rank__", None)
        if rank:
            extras["rank"] = rank
        command: commands.HybridCommand = commands.hybrid_command(
            extras=extras, **kwargs
        )(app_commands.guild_only()(callback))
        if command.app_command:
            command.app_command.extras.update(extras)
        return command

    return decorate


def guild_of(target: commands.Context | discord.Interaction) -> discord.Guild:
    if target.guild is None:
        raise Problem.from_key("checks.guild_only")
    return target.guild


def member_of(ctx: commands.Context) -> discord.Member:
    if not isinstance(ctx.author, discord.Member):
        raise Problem.from_key("checks.guild_only")
    return ctx.author


def staff(member: discord.Member, config: GuildConfig) -> bool:
    return member.guild_permissions.administrator or any(
        r.id in config.staff_roles for r in member.roles
    )


def require_admin(member: discord.Member | discord.User) -> None:
    if (
        not isinstance(member, discord.Member)
        or not member.guild_permissions.administrator
    ):
        raise Problem.from_key("checks.admin_required")


def accessible(
    member: discord.Member, channel: discord.abc.GuildChannel, config: GuildConfig
) -> bool:
    listed = channel.id in config.channels
    return channel.permissions_for(member).view_channel and (
        listed == (config.mode == "WHITELIST")
    )


async def restriction(
    bot: Moonys,
    member: discord.Member | discord.User,
    channel: Any,
    category: str,
) -> str | None:
    if not isinstance(member, discord.Member):
        return t("vi", "checks.guild_only")
    if await check_bot_owner(bot, member):
        return None
    config = await bot.db.config(member.guild.id)
    lang = config.language
    if not getattr(config, category.lower()):
        module_key = f"checks.module.{category.lower()}"
        module_label = t(lang, module_key)
        if module_label == module_key:
            module_label = category.lower()
        return t(lang, "checks.module_disabled", module=module_label)
    if member.guild_permissions.administrator:
        return None
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    if isinstance(parent, discord.abc.GuildChannel) and accessible(
        member, parent, config
    ):
        return None
    allowed = [
        c.mention
        for c in member.guild.channels
        if not isinstance(c, discord.CategoryChannel)
        and c.id != config.trap
        and accessible(member, c, config)
    ]
    return (
        t(lang, "checks.use_allowed_channels", channels=", ".join(allowed[:25]))
        if allowed
        else t(lang, "checks.no_allowed_channels")
    )


async def command_guard(ctx: commands.Context) -> bool:
    if ctx.guild is None:
        raise commands.NoPrivateMessage()
    category = ctx.command.extras.get("category") if ctx.command else None
    if not category:
        return True
    reason = await restriction(ctx.bot, ctx.author, ctx.channel, category)
    if reason:
        lang = await guild_lang(ctx.bot, ctx.guild.id)
        options: dict[str, Any] = {}
        if ctx.interaction is None:
            await attempt("Xóa tin nhắn lệnh bị giới hạn", ctx.message.delete())
            options["delete_after"] = 5
        await respond(
            ctx,
            t(lang, "checks.command_restricted_title"),
            reason,
            Tone.WARN,
            private=True,
            lang=lang,
            **options,
        )
        raise Handled()
    return True


class MoonCog(commands.Cog):
    def __init__(self, bot: Moonys) -> None:
        self.bot = bot
