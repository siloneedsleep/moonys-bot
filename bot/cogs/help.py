from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.models import GuildConfig
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    palette_for_tone,
)
from bot.ui.views import HelpOption, HelpPage, HelpView
from bot.utils.checks import (
    MoonCog,
    accessible,
    check_bot_admin,
    check_event_manager,
    check_guild_owner,
    guild_of,
    hybrid,
    is_owner_equivalent,
    member_of,
)
from bot.utils.discord_io import api, respond
from bot.utils.embed_factory import Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, load_locale, next_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

RANK_BADGES: dict[str, str] = {
    "BOT_ADMIN": "[Bot Admin]",
    "OWNER_BOT": "[Owner BOT]",
    "OWNER_SERVER": "[Owner Server]",
    "EVENT_MANAGER": "[Event Manager]",
}
RANK_NAMES: dict[str, str] = {
    "BOT_ADMIN": "Bot Admin",
    "OWNER_BOT": "Owner BOT",
    "OWNER_SERVER": "Owner Server",
    "EVENT_MANAGER": "Event Manager",
    "ADMIN": "Administrator",
}


@dataclass(frozen=True, slots=True)
class CategorySpec:
    key: str
    label_key: str
    desc_key: str
    cogs: tuple[str, ...]
    tone: Tone = Tone.BRAND
    admin_only: bool = False
    passive_key: str = ""
    dynamic_cog: str = ""

    def label(self, lang: str) -> str:
        if self.dynamic_cog:
            return f"📦 {self.dynamic_cog}"
        return t(lang, self.label_key)

    def description(self, lang: str) -> str:
        if self.dynamic_cog:
            return t(lang, "help.cat.extra.desc", cog=self.dynamic_cog)
        return t(lang, self.desc_key)

    def passive_note(self, lang: str) -> str:
        return t(lang, self.passive_key) if self.passive_key else ""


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
    cooldown_key: str
    slash_name: str = ""
    cooldown_rate: int = 0
    cooldown_per: float = 0.0


CORE_CATEGORIES: tuple[CategorySpec, ...] = (
    CategorySpec(
        key="security",
        label_key="help.cat.security.label",
        desc_key="help.cat.security.desc",
        cogs=("Security", "Quarantine", "VerifyStart"),
        tone=Tone.DANGER,
        passive_key="help.cat.security.passive",
    ),
    CategorySpec(
        key="antiscam",
        label_key="help.cat.antiscam.label",
        desc_key="help.cat.antiscam.desc",
        cogs=("Antiscam",),
        tone=Tone.WARN,
        passive_key="help.cat.antiscam.passive",
    ),
    CategorySpec(
        key="moderation",
        label_key="help.cat.moderation.label",
        desc_key="help.cat.moderation.desc",
        cogs=("Moderation",),
        tone=Tone.DANGER,
    ),
    CategorySpec(
        key="giveaway",
        label_key="help.cat.giveaway.label",
        desc_key="help.cat.giveaway.desc",
        cogs=("Giveaway",),
        tone=Tone.SUCCESS,
    ),
    CategorySpec(
        key="economy",
        label_key="help.cat.economy.label",
        desc_key="help.cat.economy.desc",
        cogs=("Economy", "Gacha", "Loan", "Progression", "Quests"),
        tone=Tone.BRAND,
    ),
    CategorySpec(key="games", label_key="owo.games", desc_key="owo.games_desc", cogs=("Gambling",)),
    CategorySpec(key="zoo", label_key="owo.zoo", desc_key="owo.zoo_desc", cogs=("Animals",)),
    CategorySpec(
        key="social", label_key="owo.social", desc_key="owo.social_desc", cogs=("FunSocial", "FunTools", "Actions"),
    ),
    CategorySpec(
        key="marriage",
        label_key="help.cat.marriage.label",
        desc_key="help.cat.marriage.desc",
        cogs=("Marriage",),
        tone=Tone.LOVE,
    ),
    CategorySpec(
        key="winter",
        label_key="help.cat.winter.label",
        desc_key="help.cat.winter.desc",
        cogs=("Winter",),
        tone=Tone.WINTER,
    ),
    CategorySpec(
        key="tet",
        label_key="help.cat.tet.label",
        desc_key="help.cat.tet.desc",
        cogs=("Tet", "TetKitchen", "TetEvents"),
        tone=Tone.TET_RED,
    ),
    CategorySpec(
        key="utility",
        label_key="help.cat.utility.label",
        desc_key="help.cat.utility.desc",
        cogs=("Utility", "MiniApp", "Birthday", "EmojiStealer", "Ask", "VoiceAI", "Notes", "TempVoice", "Confession", "Ticket", "BugReporter", "Leveling", "Booster", "Vote"),
        tone=Tone.BRAND,
    ),
    CategorySpec(
        key="tools",
        label_key="help.cat.tools.label",
        desc_key="help.cat.tools.desc",
        cogs=("Tools",),
        tone=Tone.BRAND,
    ),
    CategorySpec(
        key="admin",
        label_key="help.cat.admin.label",
        desc_key="help.cat.admin.desc",
        cogs=(
            "Setup",
            "Admin",
            "Owner",
            "Greeter",
            "VoiceStay",
            "AutoResponder",
            "Troll",
            "PickRole",
            "StatusUpdate",
            "UpdateTracker",
            "AuditLogs",
        ),
        tone=Tone.WARN,
        admin_only=True,
    ),
)

LEDGER_COOLDOWN_KEYS: dict[str, str] = {
    "daily": "help.cooldown.daily",
    "work": "help.cooldown.work",
    "hunt": "help.cooldown.hunt",
    "battle": "help.cooldown.battle",
    "pray": "help.cooldown.pray",
    "curse": "help.cooldown.pray",
    "cookie": "help.cooldown.daily",
    "rob": "help.cooldown.rob",
    "coinflip": "help.cooldown.coinflip",
    "slots": "help.cooldown.coinflip",
    "blackjack": "help.cooldown.coinflip",
    "mines": "help.cooldown.coinflip",
    "highlow": "help.cooldown.coinflip",
    "rps": "help.cooldown.coinflip",
    "snailgarden": "help.cooldown.coinflip",
    "love": "help.cooldown.love",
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


def _localized_description(info: CommandInfo, lang: str) -> str:
    key = f"help.cmd.{info.name.replace(' ', '_')}"
    if (
        key in load_locale(lang)
        or key in load_locale(DEFAULT_LANGUAGE)
        or key in load_locale("en")
    ):
        return t(lang, key)
    return info.description or t(lang, "help.no_description")


def _format_permissions(info: CommandInfo, lang: str) -> str:
    if info.rank == "BOT_ADMIN":
        return "Bot Admin"
    if info.rank == "OWNER_BOT":
        return t(lang, "help.perm_owner_bot")
    if info.rank == "OWNER_SERVER":
        return t(lang, "help.perm_owner_server")
    if info.rank == "EVENT_MANAGER":
        return t(lang, "help.perm_event_manager")
    if info.default_permissions and info.default_permissions.value:
        names: list[str] = []
        for flag, enabled in info.default_permissions:
            if not enabled:
                continue
            perm_key = f"help.perm.{flag}"
            label = t(lang, perm_key)
            names.append(label if label != perm_key else flag.replace("_", " ").title())
        if info.cog_name == "Giveaway":
            names.append(t(lang, "help.perm_giveaway_extra"))
        return ", ".join(names)
    if info.cog_name == "Quarantine":
        return t(lang, "help.perm_staff_or_admin")
    return t(lang, "help.perm_everyone")


def _format_cooldown(info: CommandInfo, lang: str) -> str:
    if info.cooldown_rate > 0:
        return t(
            lang,
            "help.cooldown.custom",
            rate=info.cooldown_rate,
            per=f"{info.cooldown_per:g}",
        )
    return t(lang, info.cooldown_key)


def _extract_cooldown(
    prefix_cmd: commands.Command[Any, Any, Any] | None,
    app_cmd: app_commands.Command[Any, Any, Any] | None,
    name: str,
) -> tuple[str, int, float]:
    if prefix_cmd is not None:
        bucket = getattr(prefix_cmd, "_buckets", None)
        cd = getattr(bucket, "_cooldown", None)
        if cd is not None:
            return "help.cooldown.custom", int(cd.rate), float(cd.per)
    if app_cmd is not None:
        for check in app_cmd.checks:
            for cell in check.__closure__ or ():
                val = cell.cell_contents
                if isinstance(val, app_commands.Cooldown):
                    return "help.cooldown.custom", int(val.rate), float(val.per)
    return LEDGER_COOLDOWN_KEYS.get(name, "help.cooldown.none"), 0, 0.0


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
    if explicit in ("BOT_ADMIN", "OWNER_BOT", "OWNER_SERVER", "EVENT_MANAGER"):
        return explicit
    for cmd in (app_cmd, prefix_cmd):
        callback = getattr(cmd, "callback", None)
        cb_rank = str(getattr(callback, "__moonys_rank__", "")).upper()
        if cb_rank in ("BOT_ADMIN", "OWNER_BOT", "OWNER_SERVER", "EVENT_MANAGER"):
            return cb_rank
    if (
        (default_perms is not None and default_perms.value != 0)
        or cog_name == "Setup"
        or _prefix_requires_admin(prefix_cmd)
    ):
        return "ADMIN"
    return ""


_FUN_SLASH_PREFIX_MAP: dict[str, str] = {
    "lock": "zoolock",
    "unlock": "zoounlock",
}
_WINTER_SLASH_PREFIX_MAP: dict[str, str] = {
    "hub": "winter",
    "giftbox": "giftbox",
    "snowball": "snowball",
    "snowman": "snowman",
    "shop": "wintershop",
    "santa": "secretsanta",
    "top": "wintertop",
    "config": "winterconfig",
}
_BIRTHDAY_SLASH_PREFIX_MAP: dict[str, str] = {
    "view": "birthday",
    "set": "birthday-set",
    "list": "birthday-list",
    "remove": "birthday-remove",
    "config": "birthday-config",
}


def discover_commands(bot: Moonys) -> dict[str, CommandInfo]:
    prefix_map: dict[str, commands.Command[Any, Any, Any]] = {
        cmd.qualified_name: cmd for cmd in bot.walk_commands() if not cmd.hidden
    }
    app_map: dict[str, app_commands.Command[Any, Any, Any]] = {}
    for cmd in bot.tree.get_commands():
        if isinstance(cmd, app_commands.Command):
            app_map[cmd.name] = cmd
        elif isinstance(cmd, app_commands.Group):
            for sub in cmd.commands:
                if isinstance(sub, app_commands.Command):
                    if cmd.name == "fun":
                        mapped_key = _FUN_SLASH_PREFIX_MAP.get(sub.name, sub.name)
                    elif cmd.name == "winter":
                        mapped_key = _WINTER_SLASH_PREFIX_MAP.get(sub.name, sub.name)
                    elif cmd.name == "birthday":
                        mapped_key = _BIRTHDAY_SLASH_PREFIX_MAP.get(sub.name, sub.name)
                    else:
                        mapped_key = sub.name
                    candidate = prefix_map.get(mapped_key)
                    if candidate is not None and (
                        getattr(candidate, "app_command", None) is sub
                        or (
                            cmd.name == "fun"
                            and sub.name in {"leaderboard", "profile", "level", "ship", "owoify", "8b", "rename", "zoo", "lock", "unlock", "moondex", "weapon", "sacrifice", "sell", "equip", "dismantle", "team", "huntbot", "autohunt", "boss", "quest", "checklist", "my", "pray", "curse"}
                            and getattr(candidate, "app_command", None) is None
                        )
                        or (
                            cmd.name == "winter"
                            and sub.name in _WINTER_SLASH_PREFIX_MAP
                        )
                        or (
                            cmd.name == "birthday"
                            and sub.name in _BIRTHDAY_SLASH_PREFIX_MAP
                        )
                    ):
                        app_map[mapped_key] = sub
                    else:
                        app_map[sub.qualified_name] = sub

    discovered: dict[str, CommandInfo] = {}
    for name in sorted(set(prefix_map) | set(app_map)):
        prefix_cmd = prefix_map.get(name)
        app_cmd = app_map.get(name)
        if app_cmd is None and isinstance(prefix_cmd, commands.HybridCommand):
            app_cmd = prefix_cmd.app_command

        cog_name = ""
        if prefix_cmd is not None and prefix_cmd.cog_name:
            cog_name = prefix_cmd.cog_name
        elif app_cmd is not None:
            binding = app_cmd.binding or getattr(app_cmd.parent, "binding", None)
            if binding is not None:
                cog_name = getattr(binding, "qualified_name", "")

        raw_desc = (
            (app_cmd.description if app_cmd and app_cmd.description else "")
            or (prefix_cmd.short_doc if prefix_cmd and prefix_cmd.short_doc else "")
            or (prefix_cmd.help if prefix_cmd and prefix_cmd.help else "")
            or ""
        )
        description = raw_desc.strip().splitlines()[0] if raw_desc.strip() else ""

        extras: dict[str, Any] = {}
        if app_cmd is not None:
            extras.update(app_cmd.extras)
        if prefix_cmd is not None:
            extras.update(prefix_cmd.extras)
        category_filter = str(extras.get("category", "")).upper()

        default_perms = app_cmd.default_permissions if app_cmd is not None else None
        rank = _detect_rank(prefix_cmd, app_cmd, extras, default_perms, cog_name)
        cd_key, cd_rate, cd_per = _extract_cooldown(prefix_cmd, app_cmd, name)

        discovered[name] = CommandInfo(
            name=name,
            aliases=tuple(prefix_cmd.aliases) if prefix_cmd is not None else (),
            cog_name=cog_name or "General",
            description=description,
            has_slash=app_cmd is not None,
            has_prefix=prefix_cmd is not None,
            slash_name=app_cmd.qualified_name if app_cmd else "",
            parameters=_extract_params(prefix_cmd, app_cmd),
            category_filter=category_filter,
            default_permissions=default_perms,
            rank=rank,
            badge=RANK_BADGES.get(rank, ""),
            cooldown_key=cd_key,
            cooldown_rate=cd_rate,
            cooldown_per=cd_per,
        )
    return discovered


async def can_view_command(
    bot: Moonys, info: CommandInfo, member: discord.Member
) -> bool:
    if info.rank == "BOT_ADMIN":
        return await check_bot_admin(bot, member, member.guild)
    if info.rank in ("OWNER_BOT", "OWNER_SERVER"):
        return await is_owner_equivalent(bot, member.guild, member)
    if info.rank == "EVENT_MANAGER":
        return await check_event_manager(bot, member.guild, member)
    if info.rank == "ADMIN":
        if await is_owner_equivalent(bot, member.guild, member):
            return True
        if member.guild_permissions.administrator:
            return True
        if info.default_permissions is not None and info.default_permissions.value != 0:
            return member.guild_permissions.is_superset(info.default_permissions)
        return False
    return True


def format_syntax(
    info: CommandInfo,
    prefix: str,
    *,
    include_params: bool = False,
    lang: str = DEFAULT_LANGUAGE,
) -> str:
    sig = ""
    if include_params and info.parameters:
        tokens = [
            f"<{p.name}>" if p.required else f"[{p.name}]" for p in info.parameters
        ]
        sig = " " + " ".join(tokens)
    parts: list[str] = []
    if info.has_slash:
        parts.append(f"`/{info.slash_name or info.name}{sig}`")
    if info.has_prefix:
        parts.append(f"`{prefix}{info.name}{sig}`")
        if not include_params:
            compact = f"`m{info.aliases[0] if info.aliases else info.name}`"
            if compact not in parts:
                parts.append(compact)
    if info.has_slash and not info.has_prefix:
        return f"{parts[0]} {t(lang, 'help.slash_only')}"
    if info.has_prefix and not info.has_slash:
        return f"{' • '.join(parts)} {t(lang, 'help.prefix_only')}"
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
                    label_key="",
                    desc_key="",
                    cogs=(cog_name,),
                    tone=Tone.BRAND,
                    dynamic_cog=cog_name,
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
    lang = config.language
    if not info.category_filter:
        return t(lang, "help.restriction_unrestricted")
    module_key = f"checks.module.{info.category_filter.lower()}"
    module_name = t(lang, module_key)
    if module_name == module_key:
        module_name = info.category_filter.title()
    if await is_owner_equivalent(bot, member.guild, member):
        return t(lang, "help.restriction_bot_owner", module=module_name)
    enabled = bool(getattr(config, info.category_filter.lower(), True))
    if not enabled:
        return t(lang, "help.restriction_disabled", module=module_name)
    if member.guild_permissions.administrator:
        return t(lang, "help.restriction_admin", module=module_name, mode=config.mode)
    parent = channel.parent if isinstance(channel, discord.Thread) else channel
    allowed_here = isinstance(parent, discord.abc.GuildChannel) and accessible(
        member, parent, config
    )
    key = "help.restriction_allowed" if allowed_here else "help.restriction_blocked"
    return t(lang, key, module=module_name, mode=config.mode)


class Help(MoonCog):
    async def _visible_commands(self, member: discord.Member) -> dict[str, CommandInfo]:
        is_owner = await is_owner_equivalent(self.bot, member.guild, member)
        is_badmin = is_owner or await check_bot_admin(self.bot, member, member.guild)
        is_em = is_owner or await check_event_manager(self.bot, member.guild, member)
        perms = member.guild_permissions
        is_guild_admin = bool(perms.administrator)

        visible: dict[str, CommandInfo] = {}
        for name, info in discover_commands(self.bot).items():
            rank = info.rank
            if rank == "BOT_ADMIN":
                allowed = is_badmin
            elif rank in ("OWNER_BOT", "OWNER_SERVER"):
                allowed = is_owner
            elif rank == "EVENT_MANAGER":
                allowed = is_em
            elif rank == "ADMIN":
                allowed = (
                    is_owner
                    or is_guild_admin
                    or (
                        info.default_permissions is not None
                        and info.default_permissions.value != 0
                        and perms.is_superset(info.default_permissions)
                    )
                )
            else:
                allowed = True
            if allowed:
                visible[name] = info
        return visible

    def _build_options(
        self, categories: list[CategorySpec], lang: str
    ) -> list[HelpOption]:
        return [
            ("overview", t(lang, "help.overview_label"), t(lang, "help.overview_desc")),
            *(
                (spec.key, spec.label(lang), spec.description(lang))
                for spec in categories
            ),
        ]

    def _bot_avatar_url(self) -> str | None:
        return self.bot.user.display_avatar.url if self.bot.user is not None else None

    @staticmethod
    def _category_accent(spec: CategorySpec) -> int:
        if spec.key in ("economy", "games"):
            return int(V2Palette.GOLD)
        if spec.key == "marriage":
            return int(V2Palette.LOVE)
        return palette_for_tone(spec.tone)

    def _render_overview(
        self,
        categories: list[CategorySpec],
        visible: dict[str, CommandInfo],
        lang: str,
        *,
        is_guild_owner_user: bool,
    ) -> HelpPage:
        prefix = self.bot.settings.prefix
        intro_lines = [
            t(lang, "help.overview_prefix", prefix=prefix),
            t(
                lang,
                "help.overview_language",
                language=t(lang, f"lang.name.{lang}"),
                code=lang,
            ),
            "",
            t(lang, "help.overview_quickstart_header"),
            t(lang, "help.overview_qs_select"),
            t(lang, "help.overview_qs_lookup", prefix=prefix),
        ]
        if is_guild_owner_user:
            intro_lines.append(t(lang, "help.overview_qs_owner"))

        category_lines = [t(lang, "help.overview_categories_header")]
        for spec in categories:
            cmds = [info for info in visible.values() if info.cog_name in spec.cogs]
            count_text = (
                t(lang, "help.count_commands", count=len(cmds))
                if cmds
                else t(lang, "help.passive_protection")
            )
            category_lines.append(f"▸ **{spec.label(lang)}** — `{count_text}`")

        return HelpPage(
            title=t(lang, "help.title"),
            subtitle=f"📌 {t(lang, 'help.overview_total', count=len(visible))}",
            sections=["\n".join(intro_lines), "\n".join(category_lines)],
            accent_color=int(V2Palette.BRAND),
            thumbnail_url=self._bot_avatar_url(),
            footer_text=t(lang, "help.category_footer", prefix=prefix),
        )

    def _render_category(
        self,
        spec: CategorySpec,
        visible: dict[str, CommandInfo],
        lang: str,
    ) -> HelpPage:
        prefix = self.bot.settings.prefix
        cmds = sorted(
            (info for info in visible.values() if info.cog_name in spec.cogs),
            key=lambda item: (
                (item.name not in {"setup", "say"}, item.name)
                if spec.key == "admin"
                else (" " in item.name, item.name)
                if spec.key == "utility"
                else (False, item.name)
            ),
        )
        lines: list[str] = []
        if cmds:
            for info in cmds:
                syntax = format_syntax(info, prefix, lang=lang)
                badge = f" `{info.badge}`" if info.badge else ""
                lines.append(f"▸ {syntax}{badge}\n• {_localized_description(info, lang)}")
        sections: list[str] = []
        if lines:
            sections.extend(lines)
        passive = spec.passive_note(lang)
        if passive:
            sections.append(passive)
        if not sections:
            sections.append(t(lang, "help.category_empty"))

        return HelpPage(
            title=spec.label(lang),
            subtitle=f"📌 {t(lang, 'help.count_commands', count=len(cmds))}",
            sections=sections,
            accent_color=self._category_accent(spec),
            thumbnail_url=self._bot_avatar_url(),
            footer_text=t(lang, "help.category_footer", prefix=prefix),
        )

    async def _render_command_detail(
        self,
        info: CommandInfo,
        member: discord.Member,
        channel: Any,
        config: GuildConfig,
    ) -> BaseV2LayoutView:
        lang = config.language
        prefix = self.bot.settings.prefix
        cmd_ref = f"/{info.slash_name or info.name}" if info.has_slash else f"{prefix}{info.name}"
        base_title = t(lang, "help.detail_title", cmd=cmd_ref)
        title = f"{base_title} {info.badge}" if info.badge else base_title
        primary_lines = [
            t(lang, "help.detail_desc", desc=_localized_description(info, lang)),
            t(
                lang,
                "help.detail_usage",
                usage=format_syntax(info, prefix, include_params=True, lang=lang),
            ),
        ]
        if info.aliases:
            alias_tokens: list[str] = []
            for alias in info.aliases:
                for token in (f"`m{alias}`", f"`{prefix}{alias}`"):
                    if token not in alias_tokens:
                        alias_tokens.append(token)
            primary_lines.append(
                t(lang, "help.detail_aliases", aliases=", ".join(alias_tokens))
            )

        if info.parameters:
            param_lines: list[str] = []
            for param in info.parameters:
                req = (
                    t(lang, "help.param_required")
                    if param.required
                    else t(lang, "help.param_optional", default=param.default)
                )
                type_key = f"help.type.{param.type_name}"
                localized_type = t(lang, type_key)
                type_label = (
                    localized_type if localized_type != type_key else param.type_name
                )
                kind = " | ".join(param.choices) if param.choices else type_label
                extra = f" — {param.description}" if param.description else ""
                param_lines.append(f"• `{param.name}` (`{kind}`, {req}){extra}")
            param_section = t(lang, "help.detail_params_header").lstrip("\n") + "\n".join(
                param_lines
            )
        else:
            param_section = t(lang, "help.detail_params_none")

        restriction_text = await _channel_restriction_status(
            self.bot, info, member, channel, config
        )
        meta_section = "\n".join(
            [
                t(
                    lang,
                    "help.detail_cooldown",
                    cooldown=_format_cooldown(info, lang),
                ).lstrip("\n"),
                t(lang, "help.detail_restriction", status=restriction_text),
                t(
                    lang,
                    "help.detail_permissions",
                    perms=_format_permissions(info, lang),
                ),
            ]
        )
        return ComponentV2Factory.build_card(
            title=title,
            emoji="📘",
            sections=["\n".join(primary_lines), param_section, meta_section],
            thumbnail_url=self._bot_avatar_url(),
            accent_color=V2Palette.BRAND,
            footer_text=t(lang, "help.category_footer", prefix=prefix),
            lang=lang,
        )

    @hybrid(name="help", aliases=["h", "trogiup", "lenh"])
    @app_commands.describe(command_name="Tên lệnh cần tra cứu chi tiết (tùy chọn)")
    async def help_command(
        self, ctx: commands.Context, *, command_name: str | None = None
    ) -> None:
        """Mở trung tâm trợ giúp tương tác hoặc tra cứu chi tiết một lệnh."""
        guild = guild_of(ctx)
        member = member_of(ctx)
        config = await self.bot.db.config(guild.id)
        lang = config.language
        prefix = self.bot.settings.prefix
        all_commands = discover_commands(self.bot)

        if command_name:
            query = command_name.strip().lower()
            known_aliases = {
                a.lower() for info in all_commands.values() for a in info.aliases
            }
            if query.startswith("/"):
                query = query[1:].strip()
            elif query not in all_commands and query not in known_aliases:
                strip_candidates = sorted(
                    {p.lower() for p in (prefix, "m") if p},
                    key=len,
                    reverse=True,
                )
                for pfx in strip_candidates:
                    if query.startswith(pfx):
                        candidate = query[len(pfx) :].strip()
                        if candidate in all_commands or candidate in known_aliases:
                            query = candidate
                            break

            found = all_commands.get(query) or next((item for item in all_commands.values() if item.slash_name == query), None)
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
                    t(lang, "help.not_found_title"),
                    t(lang, "help.not_found_body", query=query or command_name),
                    Tone.WARN,
                    private=True,
                    lang=lang,
                )
                return
            if not await can_view_command(self.bot, found, member):
                req_rank = (
                    t(lang, "help.rank.admin")
                    if found.rank == "ADMIN"
                    else RANK_NAMES.get(found.rank, t(lang, "help.rank.admin"))
                )
                await respond(
                    ctx,
                    t(lang, "help.restricted_title"),
                    t(lang, "help.restricted_body", name=found.name, rank=req_rank),
                    Tone.WARN,
                    private=True,
                    lang=lang,
                )
                return

            detail_view = await self._render_command_detail(
                found, member, ctx.channel, config
            )
            await api("Gửi trợ giúp lệnh", ctx.send(view=detail_view))
            return

        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()

        visible = await self._visible_commands(member)
        is_owner_server = await check_guild_owner(self.bot, guild, member)
        show_admin = is_owner_server or member.guild_permissions.administrator or await check_bot_admin(self.bot, member)
        categories = build_categories(self.bot, visible, show_admin_category=show_admin)
        spec_map = {spec.key: spec for spec in categories}
        options = self._build_options(categories, lang)

        async def render_page(
            key: str, *, active_lang: str | None = None
        ) -> HelpPage:
            current_lang = active_lang or await guild_lang(self.bot, guild.id)
            if key == "overview" or key not in spec_map:
                return self._render_overview(
                    categories,
                    visible,
                    current_lang,
                    is_guild_owner_user=is_owner_server,
                )
            return self._render_category(spec_map[key], visible, current_lang)

        async def toggle_language(
            interaction: discord.Interaction, current_key: str
        ) -> tuple[str, list[HelpOption], HelpPage]:
            current_cfg = await self.bot.db.config(guild.id)
            updated_lang = next_lang(current_cfg.language)
            await self.bot.db.configure(guild.id, language=updated_lang)
            new_options = self._build_options(categories, updated_lang)
            new_page = await render_page(current_key, active_lang=updated_lang)
            return updated_lang, new_options, new_page

        initial_page = self._render_overview(
            categories, visible, lang, is_guild_owner_user=is_owner_server
        )
        view = HelpView(
            member.id,
            options,
            render_page,
            initial="overview",
            initial_page=initial_page,
            timeout=60.0,
            lang=lang,
            toggle_language=toggle_language,
        )
        message = await api("Gửi menu trợ giúp", ctx.send(view=view))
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
            name for name, info in sorted(visible.items())
            if not query or any(query in token.lower() for token in (
                name, info.slash_name, *info.aliases,
                *(f"m{alias}" for alias in info.aliases), f"m{name}",
            ))
        ]
        return [
            app_commands.Choice(
                name=(
                    f"/{visible[name].slash_name or name} {visible[name].badge}"
                    if visible[name].badge
                    else f"/{visible[name].slash_name or name}"
                ),
                value=name,
            )
            for name in matches[:25]
        ]


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Help(bot))
