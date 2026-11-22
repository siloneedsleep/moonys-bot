from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import parse_qs, urlsplit

import discord

from bot.database.models import GuildConfig
from bot.ui.views import MoonModal
from bot.utils.checks import require_guild_owner
from bot.utils.discord_io import Problem, api, attempt, failure
from bot.utils.embed_factory import Tone
from bot.utils.i18n import DEFAULT_LANGUAGE, t
from bot.utils.security_helpers import can_assign_security_member_role

if TYPE_CHECKING:
    from bot.main import Moonys

SecurityTab = Literal["bots", "config"]
UnbanState = Literal["in_guild", "unbanned", "not_banned", "unban_failed"]

BOT_ID_RAW_RE = re.compile(r"^(\d{1,22})$")
BOT_ID_MENTION_RE = re.compile(r"^<@!?(\d{1,22})>$")
TRUSTED_BOTS_DISPLAY_LIMIT = 15
TRUSTED_BOTS_SELECT_LIMIT = 25


@dataclass(frozen=True, slots=True)
class SecurityStats:
    own_verified: int = 0
    eligible_restore: int = 0
    blacklisted: int = 0


class SecurityPanelService(Protocol):
    def companion_security_bot_id(self) -> int | None: ...

    async def prepare_trusted_bot(
        self, guild: discord.Guild, bot_id: int
    ) -> tuple[GuildConfig, bool, UnbanState]: ...

    async def remove_trusted_bot(
        self, guild: discord.Guild, bot_id: int
    ) -> tuple[GuildConfig, bool]: ...

    async def security_stats_snapshot(self, guild_id: int) -> SecurityStats: ...


def parse_bot_id(raw: str) -> int:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise Problem.from_key("secpanel.err.invalid_bot_id")

    for pattern in (BOT_ID_RAW_RE, BOT_ID_MENTION_RE):
        match = pattern.fullmatch(cleaned)
        if match:
            value = int(match.group(1))
            if value > 0:
                return value

    if cleaned.startswith(("http://", "https://")):
        parsed = urlsplit(cleaned)
        query_ids = parse_qs(parsed.query).get("client_id", [])
        if query_ids:
            candidate = query_ids[0].strip()
            if BOT_ID_RAW_RE.fullmatch(candidate):
                value = int(candidate)
                if value > 0:
                    return value

    raise Problem.from_key("secpanel.err.invalid_bot_id")


def parse_permission_mode(raw: str | None) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned or cleaned in ("admin", "administrator", "full"):
        return "admin"
    if cleaned in ("basic", "coban", "co_ban", "cơ bản"):
        return "basic"
    if cleaned in ("none", "0", "khong", "không"):
        return "none"
    raise Problem.from_key("secpanel.err.invalid_perm_mode")


def build_bot_invite_url(
    bot_id: int,
    guild: discord.Guild,
    *,
    perm_mode: str = "admin",
) -> str:
    mode = parse_permission_mode(perm_mode)
    if mode == "none":
        perms = discord.Permissions.none()
    elif mode == "basic":
        perms = discord.Permissions(
            view_channel=True,
            send_messages=True,
            send_messages_in_threads=True,
            embed_links=True,
            read_message_history=True,
            add_reactions=True,
            manage_messages=True,
        )
    else:
        perms = discord.Permissions(administrator=True)
    return discord.utils.oauth_url(
        bot_id,
        permissions=perms,
        guild=guild,
        scopes=("bot", "applications.commands"),
    )


def format_add_bot_notice(
    lang: str,
    bot_id: int,
    added: bool,
    unban_state: UnbanState,
) -> str:
    unban_key_map: dict[UnbanState, str] = {
        "unbanned": "secpanel.unban.unbanned",
        "not_banned": "secpanel.unban.not_banned",
        "in_guild": "secpanel.unban.in_guild",
        "unban_failed": "secpanel.unban.failed",
    }
    unban_note = t(lang, unban_key_map[unban_state])
    notice_key = (
        "secpanel.notice.bot_ready_added"
        if added
        else "secpanel.notice.bot_ready_existing"
    )
    return t(lang, notice_key, bot_id=bot_id, unban_note=unban_note)


class AddBotModal(MoonModal):
    def __init__(self, panel: SecurityPanelView, lang: str) -> None:
        super().__init__(title=t(lang, "secpanel.modal.add_title"), timeout=300)
        self.panel = panel
        self.bot_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            placeholder=t(lang, "secpanel.modal.bot_placeholder"),
            required=True,
            max_length=300,
        )
        self.perm_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
            default="admin",
            placeholder=t(lang, "secpanel.modal.perm_placeholder"),
            required=False,
            max_length=20,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "secpanel.modal.bot_label"),
                component=self.bot_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "secpanel.modal.perm_label"),
                component=self.perm_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        bot_id = parse_bot_id(self.bot_input.value)
        perm_mode = parse_permission_mode(self.perm_input.value)
        config, added, unban_state = await self.panel.service.prepare_trusted_bot(
            self.panel.guild, bot_id
        )
        invite_url = build_bot_invite_url(bot_id, self.panel.guild, perm_mode=perm_mode)
        self.panel.last_added_bot = (bot_id, invite_url)
        notice = format_add_bot_notice(config.language, bot_id, added, unban_state)
        await self.panel.refresh(interaction, config=config, notice=notice)


class SecurityActionButton(discord.ui.Button["SecurityPanelView"]):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SecurityPanelView)
        await self.view.handle_action(interaction, self.action)


class RemoveTrustedBotSelect(discord.ui.Select["SecurityPanelView"]):
    def __init__(
        self,
        guild: discord.Guild,
        bot_ids: list[int],
        lang: str,
    ) -> None:
        options: list[discord.SelectOption] = []
        for bid in bot_ids[:TRUSTED_BOTS_SELECT_LIMIT]:
            member = guild.get_member(bid)
            label = f"{member.name} ({bid})" if member else f"Bot {bid}"
            desc = (
                t(lang, "secpanel.presence.in_guild")
                if member
                else t(lang, "secpanel.presence.missing")
            )
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=str(bid),
                    description=desc[:100],
                )
            )
        super().__init__(
            placeholder=t(lang, "secpanel.select.remove_bot"),
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SecurityPanelView)
        bot_id = int(self.values[0])
        config, removed = await self.view.service.remove_trusted_bot(
            self.view.guild, bot_id
        )
        if not removed:
            raise Problem.from_key("secpanel.err.bot_not_found")
        if self.view.last_added_bot and self.view.last_added_bot[0] == bot_id:
            self.view.last_added_bot = None
        await self.view.refresh(
            interaction,
            config=config,
            notice=t(config.language, "secpanel.notice.bot_removed", bot_id=bot_id),
        )


class SecurityMemberRoleSelect(discord.ui.RoleSelect["SecurityPanelView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "secpanel.select.member_role"),
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SecurityPanelView)
        role = self.values[0]
        await self.view.set_member_role(interaction, role)


class SecurityChannelSelect(discord.ui.ChannelSelect["SecurityPanelView"]):
    def __init__(self, field_name: str, placeholder: str) -> None:
        self.field_name = field_name
        super().__init__(
            channel_types=[discord.ChannelType.text],
            placeholder=placeholder,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, SecurityPanelView)
        channel = self.values[0]
        await self.view.set_channel(interaction, self.field_name, channel.id)


class SecurityPanelView(discord.ui.LayoutView):
    def __init__(
        self,
        bot: Moonys,
        service: SecurityPanelService,
        guild: discord.Guild,
        owner_id: int,
        config: GuildConfig,
        stats: SecurityStats,
        *,
        tab: SecurityTab = "bots",
        notice: str = "",
        last_added_bot: tuple[int, str] | None = None,
        pending_reset: bool = False,
    ) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.service = service
        self.guild = guild
        self.owner_id = owner_id
        self.config = config
        self.stats = stats
        self.tab: SecurityTab = tab
        self.notice = notice
        self.last_added_bot = last_added_bot
        self.pending_reset = pending_reset
        self.message: discord.Message | None = None
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        lang = self.config.language or DEFAULT_LANGUAGE
        box: discord.ui.Container[Any] = discord.ui.Container(
            accent_color=Tone.BRAND.value
        )
        box.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(
                    f"{t(lang, 'secpanel.heading')}\n"
                    f"{t(lang, 'secpanel.subtitle', guild=self.guild.name)}"
                ),
                accessory=SecurityActionButton(
                    "refresh",
                    t(lang, "secpanel.btn.refresh"),
                    style=discord.ButtonStyle.secondary,
                ),
            )
        )
        box.add_item(
            discord.ui.ActionRow(
                SecurityActionButton(
                    "tab:bots",
                    t(lang, "secpanel.tab.bots"),
                    style=(
                        discord.ButtonStyle.primary
                        if self.tab == "bots"
                        else discord.ButtonStyle.secondary
                    ),
                ),
                SecurityActionButton(
                    "tab:config",
                    t(lang, "secpanel.tab.config"),
                    style=(
                        discord.ButtonStyle.primary
                        if self.tab == "config"
                        else discord.ButtonStyle.secondary
                    ),
                ),
            )
        )
        box.add_item(discord.ui.Separator())

        if self.tab == "bots":
            self._build_bots_tab(box, lang)
        else:
            self._build_config_tab(box, lang)

        if self.notice:
            box.add_item(discord.ui.Separator())
            box.add_item(discord.ui.TextDisplay(self.notice))

        self.add_item(box)

    def _build_bots_tab(self, box: discord.ui.Container[Any], lang: str) -> None:
        sec_id = self.service.companion_security_bot_id()
        action_buttons: list[discord.ui.Item[Any]] = []
        if sec_id is not None:
            member = self.guild.get_member(sec_id)
            presence = t(
                lang,
                "secpanel.presence.in_guild"
                if member is not None
                else "secpanel.presence.missing",
            )
            if member is None:
                perms_text = t(lang, "secpanel.perms.unknown")
            elif member.guild_permissions.administrator:
                perms_text = t(lang, "secpanel.perms.admin")
            else:
                perms_text = t(lang, "secpanel.perms.partial")
            box.add_item(
                discord.ui.TextDisplay(
                    t(
                        lang,
                        "secpanel.companion.configured",
                        bot_id=sec_id,
                        presence=presence,
                        perms=perms_text,
                    )
                )
            )
            sec_url = build_bot_invite_url(sec_id, self.guild, perm_mode="admin")
            action_buttons.append(
                discord.ui.Button(
                    label=t(lang, "secpanel.btn.invite_security"),
                    url=sec_url,
                    style=discord.ButtonStyle.link,
                )
            )
            action_buttons.append(
                SecurityActionButton(
                    "prepare_security",
                    t(lang, "secpanel.btn.prepare_security"),
                    style=discord.ButtonStyle.success,
                )
            )
        else:
            box.add_item(
                discord.ui.TextDisplay(t(lang, "secpanel.companion.unconfigured"))
            )

        action_buttons.append(
            SecurityActionButton(
                "add_bot",
                t(lang, "secpanel.btn.add_bot"),
                style=discord.ButtonStyle.primary,
            )
        )
        box.add_item(discord.ui.ActionRow(*action_buttons))
        box.add_item(discord.ui.Separator())

        trusted = self.config.trusted_bot_ids
        if trusted:
            lines: list[str] = []
            for bid in trusted[:TRUSTED_BOTS_DISPLAY_LIMIT]:
                present = self.guild.get_member(bid) is not None
                dot = "🟢" if present else "⚪"
                lines.append(f"• {dot} <@{bid}> (`{bid}`)")
            if len(trusted) > TRUSTED_BOTS_DISPLAY_LIMIT:
                lines.append(
                    t(
                        lang,
                        "secpanel.trusted.more",
                        count=len(trusted) - TRUSTED_BOTS_DISPLAY_LIMIT,
                    )
                )
            items_text = "\n".join(lines)
        else:
            items_text = t(lang, "secpanel.trusted.empty")

        box.add_item(
            discord.ui.TextDisplay(
                t(
                    lang,
                    "secpanel.trusted.section",
                    count=len(trusted),
                    items=items_text,
                )
            )
        )

        if self.last_added_bot is not None:
            added_id, added_url = self.last_added_bot
            box.add_item(
                discord.ui.ActionRow(
                    discord.ui.Button(
                        label=t(
                            lang,
                            "secpanel.btn.invite_added",
                            bot_id=added_id,
                        )[:80],
                        url=added_url,
                        style=discord.ButtonStyle.link,
                    )
                )
            )

        if trusted:
            box.add_item(
                discord.ui.ActionRow(RemoveTrustedBotSelect(self.guild, trusted, lang))
            )

    def _build_config_tab(self, box: discord.ui.Container[Any], lang: str) -> None:
        if not self.config.security_initialized:
            status_text = t(lang, "secpanel.status.inactive")
        elif self.config.security_verify_channel_id:
            status_text = t(lang, "secpanel.status.active")
        else:
            status_text = t(lang, "secpanel.status.pending")

        punishment = t(lang, f"setup.punishment.{self.config.anti_nuke_punishment}")
        box.add_item(
            discord.ui.TextDisplay(
                t(
                    lang,
                    "secpanel.config.summary",
                    status=status_text,
                    own_verified=self.stats.own_verified,
                    eligible=self.stats.eligible_restore,
                    blacklisted=self.stats.blacklisted,
                    punishment=punishment,
                )
            )
        )

        role_display = (
            f"<@&{self.config.security_member_role_id}>"
            if self.config.security_member_role_id
            else t(lang, "setup.none")
        )
        log_display = (
            f"<#{self.config.security_log_channel_id}>"
            if self.config.security_log_channel_id
            else t(lang, "setup.none")
        )
        verify_display = (
            f"<#{self.config.security_verify_channel_id}>"
            if self.config.security_verify_channel_id
            else t(lang, "setup.none")
        )

        box.add_item(
            discord.ui.TextDisplay(
                f"**{t(lang, 'secpanel.field.member_role')}** • {role_display}"
            )
        )
        box.add_item(discord.ui.ActionRow(SecurityMemberRoleSelect(lang)))

        box.add_item(
            discord.ui.TextDisplay(
                f"**{t(lang, 'secpanel.field.log_channel')}** • {log_display}"
            )
        )
        box.add_item(
            discord.ui.ActionRow(
                SecurityChannelSelect(
                    "security_log_channel_id",
                    t(lang, "secpanel.select.log_channel"),
                )
            )
        )

        box.add_item(
            discord.ui.TextDisplay(
                f"**{t(lang, 'secpanel.field.verify_channel')}** • {verify_display}"
            )
        )
        box.add_item(
            discord.ui.ActionRow(
                SecurityChannelSelect(
                    "security_verify_channel_id",
                    t(lang, "secpanel.select.verify_channel"),
                )
            )
        )

        punish_label = t(
            lang,
            "setup.btn.punish_ban"
            if self.config.anti_nuke_punishment == "strip"
            else "setup.btn.punish_strip",
        )
        punish_style = (
            discord.ButtonStyle.danger
            if self.config.anti_nuke_punishment == "strip"
            else discord.ButtonStyle.secondary
        )
        reset_label = t(
            lang,
            "secpanel.btn.reset_start_confirm"
            if self.pending_reset
            else "secpanel.btn.reset_start",
        )
        box.add_item(
            discord.ui.ActionRow(
                SecurityActionButton(
                    "toggle_punishment",
                    punish_label,
                    style=punish_style,
                ),
                SecurityActionButton(
                    "reset_start",
                    reset_label,
                    style=discord.ButtonStyle.danger,
                    disabled=not self.config.security_initialized,
                ),
            )
        )

    async def authorize(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.bot, interaction.guild, interaction.user)
        if interaction.user.id != self.owner_id or interaction.guild is None:
            raise Problem.from_key("setup.err.own_panel")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self,
        interaction: discord.Interaction,
        *,
        config: GuildConfig | None = None,
        stats: SecurityStats | None = None,
        tab: SecurityTab | None = None,
        notice: str = "",
        pending_reset: bool = False,
    ) -> None:
        self.config = config or await self.bot.db.config(self.guild.id)
        self.stats = stats or await self.service.security_stats_snapshot(self.guild.id)
        if tab is not None:
            self.tab = tab
        self.notice = notice
        self.pending_reset = pending_reset
        self._build_layout()
        if interaction.response.is_done():
            await api(
                "Cập nhật bảng Moonys Security",
                interaction.edit_original_response(view=self),
            )
        else:
            await api(
                "Cập nhật bảng Moonys Security",
                interaction.response.edit_message(view=self),
            )

    async def set_member_role(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        config = await self.bot.db.config(self.guild.id)
        if role.is_default() or not can_assign_security_member_role(role, config):
            raise Problem.from_key("secpanel.err.unsafe_member_role")
        updated = await self.bot.db.configure(
            self.guild.id, security_member_role_id=role.id
        )
        await self.refresh(
            interaction,
            config=updated,
            notice=t(
                updated.language,
                "secpanel.notice.member_role_saved",
                role=role.mention,
            ),
        )

    async def set_channel(
        self, interaction: discord.Interaction, field_name: str, channel_id: int
    ) -> None:
        updated = await self.bot.db.configure(self.guild.id, **{field_name: channel_id})
        notice_key = (
            "secpanel.notice.log_channel_saved"
            if field_name == "security_log_channel_id"
            else "secpanel.notice.verify_channel_saved"
        )
        await self.refresh(
            interaction,
            config=updated,
            notice=t(updated.language, notice_key, channel=f"<#{channel_id}>"),
        )

    async def handle_action(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        if action == "refresh":
            await self.refresh(interaction)
            return
        if action == "tab:bots":
            await self.refresh(interaction, tab="bots")
            return
        if action == "tab:config":
            await self.refresh(interaction, tab="config")
            return
        if action == "add_bot":
            lang = (await self.bot.db.config(self.guild.id)).language
            await api(
                "Mở hộp thoại thêm Bot tin cậy",
                interaction.response.send_modal(AddBotModal(self, lang)),
            )
            return
        if action == "prepare_security":
            sec_id = self.service.companion_security_bot_id()
            if sec_id is None:
                raise Problem.from_key("secpanel.err.companion_unconfigured")
            config, added, unban_state = await self.service.prepare_trusted_bot(
                self.guild, sec_id
            )
            notice = format_add_bot_notice(config.language, sec_id, added, unban_state)
            await self.refresh(interaction, config=config, notice=notice)
            return
        if action == "toggle_punishment":
            current = await self.bot.db.config(self.guild.id)
            next_mode = "ban" if current.anti_nuke_punishment == "strip" else "strip"
            updated = await self.bot.db.configure(
                self.guild.id, anti_nuke_punishment=next_mode
            )
            punishment = t(
                updated.language, f"setup.punishment.{updated.anti_nuke_punishment}"
            )
            await self.refresh(
                interaction,
                config=updated,
                notice=t(
                    updated.language,
                    "secpanel.notice.punishment_toggled",
                    punishment=punishment,
                ),
            )
            return
        if action == "reset_start":
            current = await self.bot.db.config(self.guild.id)
            if not self.pending_reset:
                await self.refresh(
                    interaction,
                    config=current,
                    notice=t(current.language, "secpanel.notice.reset_confirm"),
                    pending_reset=True,
                )
                return
            updated = await self.bot.db.configure(
                self.guild.id,
                security_initialized=False,
                security_verify_channel_id=None,
            )
            await self.refresh(
                interaction,
                config=updated,
                notice=t(updated.language, "secpanel.notice.reset_done"),
                pending_reset=False,
            )

    async def on_timeout(self) -> None:
        for item in self.walk_children():
            if isinstance(item, discord.ui.Button) and item.url is not None:
                continue
            if isinstance(
                item,
                (
                    discord.ui.Button,
                    discord.ui.Select,
                    discord.ui.RoleSelect,
                    discord.ui.ChannelSelect,
                ),
            ):
                item.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng Moonys Security khi hết hạn", self.message.edit(view=self)
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await failure(interaction, error)
