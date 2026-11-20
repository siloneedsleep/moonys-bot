from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import GuildConfig
from bot.ui.views import HelpOption, HelpView
from bot.utils.checks import (
    MoonCog,
    accessible,
    check_bot_owner,
    check_guild_owner,
    guild_of,
    hybrid,
    member_of,
)
from bot.utils.discord_io import api, respond
from bot.utils.embed_factory import EmbedFactory, Tone

if TYPE_CHECKING:
    from bot.main import Moonys

RANK_BADGES: dict[str, str] = {
    "OWNER_BOT": "[Owner BOT]",
    "OWNER_SERVER": "[Owner Server]",
}
RANK_NAMES: dict[str, str] = {
    "OWNER_BOT": "Owner BOT",
    "OWNER_SERVER": "Owner Server",
    "ADMIN": "Administrator",
}


@dataclass(frozen=True, slots=True)
class CategorySpec:
    key: str
    label: str
    description: str
    cogs: tuple[str, ...]
    tone: Tone = Tone.BRAND
    admin_only: bool = False
    passive_note: str = ""


@dataclass(frozen=True, slots=True)
class ParamInfo:
    name: str
    type_name: str
    required: bool
    default: str = ""
    choices: tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True, slots=True)
class CommandInfo:
    name: str
    aliases: tuple[str, ...]
    cog_name: str
    description: str
    has_slash: bool
    has_prefix: bool
    parameters: tuple[ParamInfo, ...]
    category_filter: str
    default_permissions: discord.Permissions | None
    rank: str
    badge: str
    cooldown_text: str
    permission_text: str


CORE_CATEGORIES: tuple[CategorySpec, ...] = (
    CategorySpec(
        key="security",
        label="🛡️ BotGuard & Security",
        description="Anti-raid, anti-nuke, panic mode & quarantine",
        cogs=("Security", "Quarantine"),
        tone=Tone.DANGER,
        passive_note=(
            "Passive protection active automatically:\n"
            "• Sliding-window burst & slow-drip raid detection + batch signatures\n"
            "• Heuristic threat scoring (0–100): auto-quarantine (65–89) & auto-ban (90+)\n"
            "• Audit-log anti-nuke (channel/role deletes, webhooks, mass bans, unverified bots)"
        ),
    ),
    CategorySpec(
        key="antiscam",
        label="🚫 Anti-Scam & Honeypot",
        description="Self-healing honeypot, phishing & impersonation shield",
        cogs=("Antiscam",),
        tone=Tone.WARN,
        passive_note=(
            "Passive protection active server-wide:\n"
            "• Self-healing `#🚫・anti-scam-trap` honeypot (bans links/keywords/forwards; 24h timeout + DM appeal for plain posts)\n"
            "• Normalized homoglyph & leetspeak scanner across messages, embeds & forwarded snapshots\n"
            "• Cross-channel spam detector (`>= 3` channels in 15s)\n"
            "• Admin/Owner display-name impersonation quarantine\n"
            "Configure the honeypot channel and staff roles via `/setup`."
        ),
    ),
    CategorySpec(
        key="giveaway",
        label="🎉 Giveaway System",
        description="Persistent giveaways, bonus tickets & MoonCoin payouts",
        cogs=("Giveaway",),
        tone=Tone.SUCCESS,
    ),
    CategorySpec(
        key="economy",
        label="💰 Economy (MoonCoin)",
        description="Wallets, daily streak, jobs, hunting, shop & coinflip",
        cogs=("Economy",),
        tone=Tone.BRAND,
    ),
    CategorySpec(
        key="marriage",
        label="💍 Marriage & Couples",
        description="Proposals, daily love, shared bank & home tiers",
        cogs=("Marriage",),
        tone=Tone.LOVE,
    ),
    CategorySpec(
        key="admin",
        label="⚙️ Admin Setup",
        description="Server setup panel, /say & owner administration",
        cogs=("Setup", "Admin"),
        tone=Tone.WARN,
        admin_only=True,
    ),
)

LEDGER_COOLDOWNS: dict[str, str] = {
    "daily": "Once per UTC day",
    "work": "30 minutes",
    "hunt": "15 minutes",
    "rob": "1 hour",
    "coinflip": "5 seconds",
    "love": "Once per UTC day (shared per couple)",
}

OPTION_TYPE_LABELS: dict[discord.AppCommandOptionType, str] = {
    discord.AppCommandOptionType.string: "text",
    discord.AppCommandOptionType.integer: "integer",
    discord.AppCommandOptionType.number: "number",
    discord.AppCommandOptionType.boolean: "boolean",
    discord.AppCommandOptionType.user: "member",
    discord.AppCommandOptionType.channel: "channel",
    discord.AppCommandOptionType.role: "role",
    discord.AppCommandOptionType.mentionable: "mentionable",
    discord.AppCommandOptionType.attachment: "attachment",
}


def _format_permissions(
    perms: discord.Permissions | None, cog_name: str, rank: str
) -> str:
    if rank == "OWNER_BOT":
        return "Owner BOT"
    if rank == "OWNER_SERVER":
        return "Owner Server (or Owner BOT)"
    if perms and perms.value:
        names = [flag.replace("_", " ").title() for flag, enabled in perms if enabled]
        if cog_name == "Giveaway":
            names.append("or Configured Staff Role")
        return ", ".join(names)
    if cog_name == "Quarantine":
        return "Administrator or Configured Staff Role"
    return "Everyone"


def _extract_cooldown(
    prefix_cmd: commands.Command[Any, Any, Any] | None,
    app_cmd: app_commands.Command[Any, Any, Any] | None,
    name: str,
) -> str:
    if prefix_cmd is not None:
        bucket = getattr(prefix_cmd, "_buckets", None)
        cd = getattr(bucket, "_cooldown", None)
        if cd is not None:
            return f"{cd.rate} use(s) per {cd.per:g}s"
    if app_cmd is not None:
        for check in app_cmd.checks:
            for cell in check.__closure__ or ():
                val = cell.cell_contents
                if isinstance(val, app_commands.Cooldown):
                    return f"{val.rate} use(s) per {val.per:g}s"
    return LEDGER_COOLDOWNS.get(name, "None")


def _extract_params(
    prefix_cmd: commands.Command[Any, Any, Any] | None,
    app_cmd: app_commands.Command[Any, Any, Any] | None,
) -> tuple[ParamInfo, ...]:
    if app_cmd is not None:
        items: list[ParamInfo] = []
        for param in app_cmd.parameters:
            desc = "" if param.description in ("", "…") else param.description
            default = (
                ""
                if param.required or param.default is discord.utils.MISSING
                else str(param.default)
            )
            items.append(
                ParamInfo(
                    name=param.name,
                    type_name=OPTION_TYPE_LABELS.get(param.type, "value"),
                    required=param.required,
                    default=default,
                    choices=tuple(choice.name for choice in param.choices),
                    description=desc,
                )
            )
        return tuple(items)
    if prefix_cmd is not None:
        items = []
        for name, cmd_param in prefix_cmd.clean_params.items():
            required = cmd_param.default is inspect.Parameter.empty
            default = "" if required else str(cmd_param.default)
            ann = (
                cmd_param.annotation.__name__
                if isinstance(cmd_param.annotation, type)
                else str(cmd_param.annotation)
                if cmd_param.annotation is not inspect.Parameter.empty
                else "value"
            )
            items.append(
                ParamInfo(
                    name=name,
                    type_name=ann,
                    required=required,
                    default=default,
                )
            )
        return tuple(items)
    return ()


def _prefix_requires_admin(cmd: commands.Command[Any, Any, Any] | None) -> bool:
    if cmd is None:
        return False
    for check in cmd.checks:
        for cell in check.__closure__ or ():
            val = cell.cell_contents
            if isinstance(val, dict) and (
                val.get("administrator") or val.get("manage_guild")
            ):
                return True
    return False


def _detect_rank(
    prefix_cmd: commands.Command[Any, Any, Any] | None,
    app_cmd: app_commands.Command[Any, Any, Any] | None,
    extras: dict[str, Any],
    default_perms: discord.Permissions | None,
    cog_name: str,
) -> str:
    explicit = str(extras.get("rank", "")).upper()
    if explicit in ("OWNER_BOT", "OWNER_SERVER"):
        return explicit
    for cmd in (app_cmd, prefix_cmd):
        callback = getattr(cmd, "callback", None)
        cb_rank = str(getattr(callback, "__moonys_rank__", "")).upper()
        if cb_rank in ("OWNER_BOT", "OWNER_SERVER"):
            return cb_rank
    if (
        (default_perms is not None and default_perms.value != 0)
        or cog_name == "Setup"
        or _prefix_requires_admin(prefix_cmd)
    ):
        return "ADMIN"
    return ""


def discover_commands(bot: Moonys) -> dict[str, CommandInfo]:
    prefix_map: dict[str, commands.Command[Any, Any, Any]] = {
        cmd.name: cmd for cmd in bot.commands if not cmd.hidden
    }
    app_map: dict[str, app_commands.Command[Any, Any, Any]] = {
        cmd.name: cmd
        for cmd in bot.tree.get_commands()
        if isinstance(cmd, app_commands.Command)
    }

    discovered: dict[str, CommandInfo] = {}
    for name in sorted(set(prefix_map) | set(app_map)):
        prefix_cmd = prefix_map.get(name)
        app_cmd = app_map.get(name)
        if app_cmd is None and isinstance(prefix_cmd, commands.HybridCommand):
            app_cmd = prefix_cmd.app_command

        cog_name = ""
        if prefix_cmd is not None and prefix_cmd.cog_name:
            cog_name = prefix_cmd.cog_name
        elif app_cmd is not None and app_cmd.binding is not None:
            cog_name = getattr(app_cmd.binding, "qualified_name", "")

        raw_desc = (
            (app_cmd.description if app_cmd and app_cmd.description else "")
            or (prefix_cmd.short_doc if prefix_cmd and prefix_cmd.short_doc else "")
            or (prefix_cmd.help if prefix_cmd and prefix_cmd.help else "")
            or "No description provided."
        )
        description = raw_desc.strip().splitlines()[0]

        extras: dict[str, Any] = {}
        if app_cmd is not None:
            extras.update(app_cmd.extras)
        if prefix_cmd is not None:
            extras.update(prefix_cmd.extras)
        category_filter = str(extras.get("category", "")).upper()

        default_perms = app_cmd.default_permissions if app_cmd is not None else None
        rank = _detect_rank(prefix_cmd, app_cmd, extras, default_perms, cog_name)

        discovered[name] = CommandInfo(
            name=name,
            aliases=tuple(prefix_cmd.aliases) if prefix_cmd is not None else (),
            cog_name=cog_name or "General",
            description=description,
            has_slash=app_cmd is not None,
            has_prefix=prefix_cmd is not None,
            parameters=_extract_params(prefix_cmd, app_cmd),
            category_filter=category_filter,
            default_permissions=default_perms,
            rank=rank,
            badge=RANK_BADGES.get(rank, ""),
            cooldown_text=_extract_cooldown(prefix_cmd, app_cmd, name),
            permission_text=_format_permissions(default_perms, cog_name, rank),
        )
    return discovered


async def can_view_command(
    bot: Moonys, info: CommandInfo, member: discord.Member
) -> bool:
    if info.rank == "OWNER_BOT":
        return await check_bot_owner(bot, member)
    if info.rank == "OWNER_SERVER":
        return await check_guild_owner(bot, member.guild, member)
    if info.rank == "ADMIN":
        return (
            await check_bot_owner(bot, member) or member.guild_permissions.administrator
        )
    return True


def format_syntax(
    info: CommandInfo, prefix: str, *, include_params: bool = False
) -> str:
    sig = ""
    if include_params and info.parameters:
        tokens = [
            f"<{p.name}>" if p.required else f"[{p.name}]" for p in info.parameters
        ]
        sig = " " + " ".join(tokens)
    parts: list[str] = []
    if info.has_slash:
        parts.append(f"`/{info.name}{sig}`")
    if info.has_prefix:
        parts.append(f"`{prefix}{info.name}{sig}`")
    if info.has_slash and not info.has_prefix:
        return f"{parts[0]} *(Slash only)*"
    if info.has_prefix and not info.has_slash:
        return f"{parts[0]} *(Prefix only)*"
    return " • ".join(parts)


def build_categories(
    bot: Moonys,
    visible: dict[str, CommandInfo],
    *,
    show_admin_category: bool,
) -> list[CategorySpec]:
    known_cogs = {cog for spec in CORE_CATEGORIES for cog in spec.cogs} | {"Help"}
    specs = [
        spec for spec in CORE_CATEGORIES if show_admin_category or not spec.admin_only
    ]
    visible_cogs = {info.cog_name for info in visible.values()}
    for cog_name in sorted(bot.cogs):
        if cog_name not in known_cogs and cog_name in visible_cogs:
            specs.append(
                CategorySpec(
                    key=f"cog:{cog_name.lower()}",
                    label=f"📦 {cog_name}",
                    description=f"{cog_name} module commands",
                    cogs=(cog_name,),
                    tone=Tone.BRAND,
                )
            )
    return specs


async def _channel_restriction_status(
    bot: Moonys,
    info: CommandInfo,
    member: discord.Member,
    channel: Any,
    config: GuildConfig,
) -> str:
    if not info.category_filter:
        return "Unrestricted (available in all server channels)"
    if await check_bot_owner(bot, member):
        return f"{info.category_filter.title()} channel filter • Owner BOT bypasses all guild restrictions"
    module_name = info.category_filter.title()
    enabled = bool(getattr(config, info.category_filter.lower(), True))
    if not enabled:
        return f"**{module_name} module is currently disabled** in this server"
    if member.guild_permissions.administrator:
        return f"{module_name} channel filter (**{config.mode}**) • Admins bypass channel restrictions"
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    allowed_here = isinstance(parent, discord.abc.GuildChannel) and accessible(
        member, parent, config
    )
    status = "Allowed in this channel" if allowed_here else "Blocked in this channel"
    return f"{module_name} channel filter (**{config.mode}**) • {status}"


class Help(MoonCog):
    async def _visible_commands(self, member: discord.Member) -> dict[str, CommandInfo]:
        visible: dict[str, CommandInfo] = {}
        for name, info in discover_commands(self.bot).items():
            if await can_view_command(self.bot, info, member):
                visible[name] = info
        return visible

    def _render_overview(
        self,
        categories: list[CategorySpec],
        visible: dict[str, CommandInfo],
        *,
        is_guild_owner_user: bool,
    ) -> discord.Embed:
        prefix = self.bot.settings.prefix
        lines = [
            f"**Total commands available:** **{len(visible)}**",
            f"**Bot prefix:** `{prefix}` • **Slash commands:** `/` (e.g. `/command` or `{prefix}command`)",
            "",
            "**Quick-start guide:**",
            "• Select a category in the menu below to browse commands.",
            f"• Run `/help <command>` or `{prefix}help <command>` for full parameters, cooldowns, and channel rules.",
        ]
        if is_guild_owner_user:
            lines.append(
                "• Server & Bot Owners can configure channels, honeypot, and thresholds with `/setup` `[Owner Server]`."
            )
        lines.append("")
        lines.append("**Categories:**")
        for spec in categories:
            cmds = [info for info in visible.values() if info.cog_name in spec.cogs]
            count_text = f"{len(cmds)} command(s)" if cmds else "Passive protection"
            lines.append(f"• **{spec.label}** — {count_text}")
        return EmbedFactory.build(
            "Moonys BOT • Help Center", "\n".join(lines), Tone.BRAND
        )

    def _render_category(
        self,
        spec: CategorySpec,
        visible: dict[str, CommandInfo],
    ) -> discord.Embed:
        prefix = self.bot.settings.prefix
        cmds = sorted(
            (info for info in visible.values() if info.cog_name in spec.cogs),
            key=lambda item: item.name,
        )
        lines: list[str] = []
        if cmds:
            for info in cmds:
                syntax = format_syntax(info, prefix)
                badge = f" `{info.badge}`" if info.badge else ""
                lines.append(f"{syntax}{badge}\n↳ {info.description}")
        if spec.passive_note:
            if lines:
                lines.append("")
            lines.append(spec.passive_note)
        if not lines:
            lines.append("No commands are available in this category for your role.")
        lines.append(
            f"\nUse `/help <command>` or `{prefix}help <command>` for detailed usage."
        )
        return EmbedFactory.build(spec.label, "\n".join(lines), spec.tone)

    async def _render_command_detail(
        self,
        info: CommandInfo,
        member: discord.Member,
        channel: Any,
        config: GuildConfig,
    ) -> discord.Embed:
        prefix = self.bot.settings.prefix
        base_title = (
            f"Help • /{info.name}" if info.has_slash else f"Help • {prefix}{info.name}"
        )
        title = f"{base_title} {info.badge}" if info.badge else base_title
        lines = [
            f"**Description:** {info.description}",
            f"**Usage:** {format_syntax(info, prefix, include_params=True)}",
        ]
        if info.aliases:
            alias_text = ", ".join(f"`{prefix}{a}`" for a in info.aliases)
            lines.append(f"**Aliases:** {alias_text}")

        if info.parameters:
            param_lines: list[str] = []
            for param in info.parameters:
                req = (
                    "required"
                    if param.required
                    else f"optional, default `{param.default}`"
                )
                kind = " | ".join(param.choices) if param.choices else param.type_name
                extra = f" — {param.description}" if param.description else ""
                param_lines.append(f"• `{param.name}` (`{kind}`, {req}){extra}")
            lines.append("\n**Parameters:**\n" + "\n".join(param_lines))
        else:
            lines.append("**Parameters:** None")

        restriction_text = await _channel_restriction_status(
            self.bot, info, member, channel, config
        )
        lines.extend(
            [
                f"\n**Cooldown:** {info.cooldown_text}",
                f"**Channel restriction:** {restriction_text}",
                f"**Required permissions:** {info.permission_text}",
            ]
        )
        return EmbedFactory.build(title, "\n".join(lines), Tone.BRAND)

    @hybrid(name="help")
    @app_commands.describe(command_name="Optional command name to inspect in detail")
    async def help_command(
        self, ctx: commands.Context, command_name: str | None = None
    ) -> None:
        """Browse interactive help categories or inspect a single command."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        prefix = self.bot.settings.prefix
        all_commands = discover_commands(self.bot)

        if command_name:
            query = command_name.strip().lower()
            if query.startswith("/"):
                query = query[1:]
            elif prefix and query.startswith(prefix.lower()):
                query = query[len(prefix) :]
            query = query.strip()

            found = all_commands.get(query)
            if found is None:
                found = next(
                    (
                        info
                        for info in all_commands.values()
                        if query in (a.lower() for a in info.aliases)
                    ),
                    None,
                )
            if found is None:
                await respond(
                    ctx,
                    "Command unavailable",
                    f"Command `{query or command_name}` was not found.",
                    Tone.WARN,
                    private=True,
                )
                return
            if not await can_view_command(self.bot, found, member):
                req_rank = RANK_NAMES.get(found.rank, "Administrator")
                await respond(
                    ctx,
                    "Command restricted",
                    f"Command `{found.name}` requires **{req_rank}** permission.",
                    Tone.WARN,
                    private=True,
                )
                return

            config = await self.bot.db.config(guild.id)
            embed = await self._render_command_detail(
                found, member, ctx.channel, config
            )
            await api("Send command help", ctx.send(embed=embed))
            return

        visible = await self._visible_commands(member)
        is_owner_server = await check_guild_owner(self.bot, guild, member)
        categories = build_categories(
            self.bot, visible, show_admin_category=is_owner_server
        )
        spec_map = {spec.key: spec for spec in categories}
        options: list[HelpOption] = [
            ("overview", "🏠 Overview", "Summary, prefix & quick-start guide"),
            *((spec.key, spec.label, spec.description) for spec in categories),
        ]

        async def render_page(key: str) -> discord.Embed:
            current_visible = await self._visible_commands(member)
            if key == "overview" or key not in spec_map:
                return self._render_overview(
                    categories,
                    current_visible,
                    is_guild_owner_user=is_owner_server,
                )
            return self._render_category(spec_map[key], current_visible)

        embed = self._render_overview(
            categories, visible, is_guild_owner_user=is_owner_server
        )
        view = HelpView(
            member.id, options, render_page, initial="overview", timeout=60.0
        )
        message = await api("Send help menu", ctx.send(embed=embed, view=view))
        view.message = message

    @help_command.autocomplete("command_name")
    async def help_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not isinstance(interaction.user, discord.Member):
            return []
        query = current.strip().lower().lstrip("/")
        visible = await self._visible_commands(interaction.user)
        matches = [
            name for name in sorted(visible) if not query or query in name.lower()
        ]
        return [
            app_commands.Choice(
                name=(
                    f"/{name} {visible[name].badge}"
                    if visible[name].badge
                    else f"/{name}"
                ),
                value=name,
            )
            for name in matches[:25]
        ]


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Help(bot))
