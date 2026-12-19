from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import (
    BUILTIN_BOT_ADMIN_ROLE_IDS,
    BUILTIN_EVENT_MANAGER_ROLE_IDS,
    BUILTIN_STAFF_ROLE_IDS,
)
from bot.database.models import (
    DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID,
    DEFAULT_BOT_LOCK_REASON,
    BotSettings,
    GuildConfig,
)
from bot.utils.discord_io import Problem, RankDenied, api, attempt, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import guild_lang, t
from bot.utils.security_helpers import trusted_owner_ids

if TYPE_CHECKING:
    from bot.main import Moonys
RankTier = Literal["BOT_ADMIN", "OWNER_BOT", "OWNER_SERVER", "EVENT_MANAGER"]
T = TypeVar("T")


class Handled(commands.CheckFailure):
    pass


class BotCommandsLockedError(Handled, app_commands.CheckFailure):
    """Raised when global bot maintenance lock blocks a non-owner command."""

    def __init__(
        self,
        reason: str = DEFAULT_BOT_LOCK_REASON,
        notice_channel_id: int = DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID,
    ) -> None:
        self.reason = reason
        self.notice_channel_id = notice_channel_id
        super().__init__(reason)


def is_bot_owner_id(
    user_id: int | None, *, bot: Moonys | None = None
) -> bool:
    """Return True if *user_id* belongs to Owner BOT (papa)."""
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return False
    return user_id in trusted_owner_ids(bot, None)


def build_papa_ai_prompt(
    user_id: int | None,
    speaker_name: str = "",
    *,
    bot: Moonys | None = None,
) -> str:
    """Return a system instruction snippet enforcing papa/con addressing for Owner BOT."""
    if not is_bot_owner_id(user_id, bot=bot):
        return ""
    label = speaker_name.strip()
    who = f"{label} (Owner BOT)" if label else "Owner BOT"
    return (
        f"Quy tắc xưng hô BẮT BUỘC cho lượt này: Người đang nói chuyện với bạn là {who} — "
        "tức là papa của bạn. Bạn PHẢI gọi người đó là 'papa' và tự xưng mình là 'con' "
        "(ví dụ: 'Dạ papa, con...'), giữ thái độ thân thương, lễ phép và hợp tác."
    )


async def is_owner_bot_user(
    bot: Moonys, user: discord.abc.Snowflake | int
) -> bool:
    uid = user if isinstance(user, int) else getattr(user, "id", None)
    if not isinstance(uid, int):
        return False
    if is_bot_owner_id(uid, bot=bot):
        return True
    target = discord.Object(id=uid) if isinstance(user, int) else user
    try:
        return bool(await bot.is_owner(target))  # type: ignore[arg-type]
    except (discord.HTTPException, AttributeError, RuntimeError, TypeError):
        return False


_is_bot_owner_only = is_owner_bot_user


async def _owner_settings(bot: Moonys) -> BotSettings | None:
    db = getattr(bot, "db", None)
    getter = getattr(db, "get", None)
    if getter is None:
        return None
    try:
        settings = await getter(BotSettings, 0)
    except (RuntimeError, OSError, ValueError, TypeError, AttributeError):
        return None
    return settings if isinstance(settings, BotSettings) else None


async def is_owner_equivalent(
    bot: Moonys,
    guild: discord.Guild | None,
    user: discord.abc.Snowflake | int | None,
) -> bool:
    """Return True if *user* is Bot Owner OR the Owner of *guild* (in-guild parity)."""
    if user is None:
        return False
    uid = user if isinstance(user, int) else getattr(user, "id", None)
    if not isinstance(uid, int):
        return False
    settings = await _owner_settings(bot)
    if settings is not None and settings.owners_resigned:
        return False
    if settings is not None and uid in settings.deputy_owner_ids:
        return True
    resolved_guild = guild if guild is not None else getattr(user, "guild", None)
    guild_owner_id = (
        getattr(resolved_guild, "owner_id", None)
        if resolved_guild is not None
        else None
    )
    if isinstance(guild_owner_id, int) and guild_owner_id > 0 and uid == guild_owner_id:
        return True
    return await _is_bot_owner_only(bot, user)


async def is_give_unlimited_owner(
    bot: Moonys,
    guild: discord.Guild | None,
    user_id: int,
) -> bool:
    return await is_owner_equivalent(bot, guild, int(user_id))


def _member_role_ids(
    guild: discord.Guild | None,
    user: discord.abc.User,
) -> set[int]:
    member = (
        user
        if isinstance(user, discord.Member)
        else (guild.get_member(user.id) if guild is not None else None)
    )
    if member is None:
        return set()
    return {role.id for role in getattr(member, "roles", ())}


async def check_bot_admin(
    bot: Moonys,
    user: discord.abc.User,
    guild: discord.Guild | None = None,
) -> bool:
    resolved_guild = guild if guild is not None else getattr(user, "guild", None)
    if await is_owner_equivalent(bot, resolved_guild, user):
        return True
    if _member_role_ids(resolved_guild, user) & BUILTIN_BOT_ADMIN_ROLE_IDS:
        return True
    return user.id in (await bot.db.get(BotSettings, 0)).bot_admin_ids


async def check_bot_owner(
    bot: Moonys,
    user: discord.abc.User,
    guild: discord.Guild | None = None,
) -> bool:
    resolved_guild = guild if guild is not None else getattr(user, "guild", None)
    return await is_owner_equivalent(bot, resolved_guild, user)


async def check_guild_owner(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> bool:
    return await is_owner_equivalent(bot, guild, user)


async def check_event_manager(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> bool:
    if await is_owner_equivalent(bot, guild, user):
        return True
    if guild is None:
        return False
    role_ids = _member_role_ids(guild, user)
    if role_ids & BUILTIN_EVENT_MANAGER_ROLE_IDS:
        return True
    config = await bot.db.config(guild.id)
    if user.id in config.event_manager_user_ids:
        return True
    return bool(role_ids & set(config.event_manager_role_ids))


async def require_bot_admin(
    bot: Moonys,
    user: discord.abc.User,
    guild: discord.Guild | None = None,
) -> None:
    if not await check_bot_admin(bot, user, guild):
        raise RankDenied("Bot Admin")


async def require_bot_owner(
    bot: Moonys,
    user: discord.abc.User,
    guild: discord.Guild | None = None,
) -> None:
    resolved_guild = guild if guild is not None else getattr(user, "guild", None)
    if not await is_owner_equivalent(bot, resolved_guild, user):
        raise RankDenied("Owner BOT")


async def require_guild_owner(
    bot: Moonys, guild: discord.Guild | None, user: discord.abc.User
) -> None:
    if not await is_owner_equivalent(bot, guild, user):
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
            await require_bot_owner(bot, ctx.author, ctx.guild)
        elif tier == "BOT_ADMIN":
            await require_bot_admin(bot, ctx.author, ctx.guild)
        elif tier == "OWNER_SERVER":
            await require_guild_owner(bot, ctx.guild, ctx.author)
        else:
            await require_event_manager(bot, ctx.guild, ctx.author)
        return True

    async def app_check(interaction: discord.Interaction) -> bool:
        bot = cast("Moonys", interaction.client)
        if tier == "OWNER_BOT":
            await require_bot_owner(bot, interaction.user, interaction.guild)
        elif tier == "BOT_ADMIN":
            await require_bot_admin(bot, interaction.user, interaction.guild)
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
    return _rank_decorator("BOT_ADMIN")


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
        r.id in config.staff_roles or r.id in BUILTIN_STAFF_ROLE_IDS
        for r in member.roles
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
    if await is_owner_equivalent(bot, member.guild, member):
        return None
    config = await bot.db.config(member.guild.id)
    lang = config.language
    if not getattr(config, category.lower(), True):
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


def build_bot_locked_v2_view(
    config: GuildConfig, *, lang: str | None = None
) -> discord.ui.LayoutView:
    from bot.ui.v2_factory import ComponentV2Factory, V2Palette

    use_lang = lang or config.language
    reason = (config.bot_lock_reason or DEFAULT_BOT_LOCK_REASON).strip()
    notice_channel_id = (
        config.bot_lock_notice_channel_id or DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID
    )
    return ComponentV2Factory.build_card(
        title=t(use_lang, "botlock.blocked_title"),
        sections=[
            t(
                use_lang,
                "botlock.blocked_body",
                reason=reason,
                notice_channel_id=notice_channel_id,
            )
        ],
        accent_color=V2Palette.WARNING,
        footer_text=t(use_lang, "botlock.blocked_footer"),
        lang=use_lang,
    )


async def check_bot_commands_lock(
    target: commands.Context[Any] | discord.Interaction,
) -> None:
    from bot.ui.v2_factory import ComponentV2Factory

    if isinstance(target, discord.Interaction):
        bot = cast("Moonys", getattr(target, "client", None))
        guild = getattr(target, "guild", None)
        user = getattr(target, "user", None)
        is_private = True
    else:
        bot = cast("Moonys", getattr(target, "bot", None))
        guild = getattr(target, "guild", None)
        user = getattr(target, "author", None)
        is_private = getattr(target, "interaction", None) is not None

    if guild is None or bot is None or not hasattr(bot, "db"):
        return
    if await is_owner_equivalent(bot, guild, user):
        return

    cfg = await bot.db.config(guild.id)
    if not getattr(cfg, "bot_commands_locked", False):
        return

    view = build_bot_locked_v2_view(cfg, lang=cfg.language)
    await ComponentV2Factory.send_v2(
        target,
        view,
        private=is_private,
        allowed_mentions=discord.AllowedMentions.none(),
        action="Thông báo khóa lệnh bảo trì",
    )
    raise BotCommandsLockedError(cfg.bot_lock_reason, cfg.bot_lock_notice_channel_id)


async def command_guard(ctx: commands.Context) -> bool:
    if ctx.guild is None:
        raise commands.NoPrivateMessage()
    await check_bot_commands_lock(ctx)
    from bot.utils.ban_guard import enforce_bot_ban
    from bot.utils.debt_guard import enforce_debt_command_lock

    await enforce_bot_ban(ctx)
    await enforce_debt_command_lock(ctx)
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
        from bot.ui.command_errors_v2 import MEMBER_V2_COMMANDS
        from bot.ui.v2_factory import ComponentV2Factory, V2Palette

        root = ctx.command.qualified_name.split()[0] if ctx.command else ""
        if root in MEMBER_V2_COMMANDS:
            view = ComponentV2Factory.build_card(title=t(lang, "checks.command_restricted_title"),
                                                sections=[reason], accent_color=V2Palette.WARNING)
            if ctx.interaction is not None:
                options["ephemeral"] = True
            options["allowed_mentions"] = discord.AllowedMentions.none()
            await api("Thông báo giới hạn lệnh", ctx.send(view=view, **options))
        else:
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
