from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import discord

from bot.cogs.giveaway import parse_hex_color, validate_hex_color, validate_image_url
from bot.database.models import BirthdayConfig, GuildConfig
from bot.services.ledger import MAX_ADMIN_AMOUNT
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.birthday_helper import (
    build_birthday_celebration_payload,
    format_utc_offset,
    parse_bool_flag,
    render_birthday_text,
    resolve_timezone,
)
from bot.utils.checks import require_guild_owner
from bot.utils.discord_io import Problem, api, attempt, failure
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.main import Moonys


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def render_birthday_overview(
    guild: discord.Guild,
    cfg: BirthdayConfig,
    *,
    lang: str = DEFAULT_LANGUAGE,
    notice: str | None = None,
) -> str:
    state = t(
        lang, "birthday.cfg.state_on" if cfg.enabled else "birthday.cfg.state_off"
    )
    channel_text = (
        f"<#{cfg.channel_id}>" if cfg.channel_id else t(lang, "birthday.cfg.not_set")
    )
    role_text = (
        f"<@&{cfg.birthday_role_id}>"
        if cfg.birthday_role_id
        else t(lang, "birthday.cfg.not_set")
    )
    reward_text = (
        t(lang, "birthday.cfg.reward_value", amount=cfg.reward_mooncoin)
        if cfg.reward_mooncoin > 0
        else t(lang, "birthday.cfg.reward_disabled")
    )
    tz_offset = format_utc_offset(resolve_timezone(cfg.timezone))
    hour_text = f"{cfg.announce_hour:02d}:00 {tz_offset} (`{cfg.timezone}`)"
    ping_text = t(
        lang,
        "birthday.cfg.ping_everyone_on"
        if cfg.ping_everyone
        else "birthday.cfg.ping_everyone_off",
    )
    lines = [
        t(lang, "birthday.cfg.heading"),
        t(
            lang,
            "birthday.cfg.overview_body",
            state=state,
            channel=channel_text,
            role=role_text,
            reward=reward_text,
            hour=hour_text,
            ping=ping_text,
        ),
    ]
    if notice:
        lines.append(f"\n> {notice}")
    return "\n".join(lines)


def render_birthday_preview(
    guild: discord.Guild,
    cfg: BirthdayConfig,
    *,
    sample_member: discord.Member | None,
    lang: str = DEFAULT_LANGUAGE,
    bot: discord.Client | None = None,
) -> str:
    if sample_member is not None:
        outside = render_birthday_text(
            cfg.outside_text,
            member=sample_member,
            guild=guild,
            age=20,
            reward_mooncoin=cfg.reward_mooncoin,
            lang=lang,
            bot=bot,
        )
        title = render_birthday_text(
            cfg.embed_title,
            member=sample_member,
            guild=guild,
            age=20,
            reward_mooncoin=cfg.reward_mooncoin,
            lang=lang,
            bot=bot,
        )
        desc = render_birthday_text(
            cfg.embed_description,
            member=sample_member,
            guild=guild,
            age=20,
            reward_mooncoin=cfg.reward_mooncoin,
            lang=lang,
            bot=bot,
        )
    else:
        outside = resolve_emoji_shortcodes(cfg.outside_text, guild, bot=bot)
        title = resolve_emoji_shortcodes(cfg.embed_title, guild, bot=bot)
        desc = resolve_emoji_shortcodes(cfg.embed_description, guild, bot=bot)
    if cfg.ping_everyone and "@everyone" not in outside:
        outside = f"@everyone {outside}".strip()
    banner_text = (
        f"[Banner]({cfg.embed_banner_url})"
        if cfg.embed_banner_url
        else t(lang, "birthday.cfg.not_set")
    )
    return "\n".join(
        [
            t(lang, "birthday.cfg.preview_heading"),
            t(
                lang,
                "birthday.cfg.preview_body",
                outside=_truncate(outside, 200) or t(lang, "birthday.cfg.empty"),
                title=_truncate(title, 120) or t(lang, "birthday.cfg.empty"),
                desc=_truncate(desc, 380) or t(lang, "birthday.cfg.empty"),
                color=cfg.embed_color,
                banner=banner_text,
            ),
            t(lang, "birthday.cfg.placeholders_hint"),
        ]
    )


class BirthdayRewardScheduleModal(MoonModal):
    def __init__(
        self,
        panel: BirthdayConfigView,
        cfg: BirthdayConfig,
        lang: str,
    ) -> None:
        super().__init__(
            title=t(lang, "birthday.modal.reward_title")[:45],
            timeout=300,
        )
        self.panel = panel
        self.reward_input: discord.ui.TextInput = discord.ui.TextInput(
            default=str(cfg.reward_mooncoin),
            placeholder="5000 (0 = tắt quà MoonCoin)",
            required=True,
            max_length=15,
        )
        self.hour_input: discord.ui.TextInput = discord.ui.TextInput(
            default=str(cfg.announce_hour),
            placeholder="0 - 23 (0 = 00:00 nửa đêm UTC+7)",
            required=True,
            max_length=4,
        )
        self.ping_input: discord.ui.TextInput = discord.ui.TextInput(
            default="yes" if cfg.ping_everyone else "no",
            placeholder="yes hoặc no",
            required=True,
            max_length=10,
        )
        for label_key, item in (
            ("birthday.modal.reward_label", self.reward_input),
            ("birthday.modal.hour_label", self.hour_input),
            ("birthday.modal.ping_label", self.ping_input),
        ):
            self.add_item(
                discord.ui.Label(text=t(lang, label_key)[:45], component=item)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        try:
            reward = int(self.reward_input.value.strip().replace(",", ""))
        except ValueError as exc:
            raise Problem.from_key(
                "birthday.err.reward_range", max_amount=MAX_ADMIN_AMOUNT
            ) from exc
        if not 0 <= reward <= MAX_ADMIN_AMOUNT:
            raise Problem.from_key(
                "birthday.err.reward_range", max_amount=MAX_ADMIN_AMOUNT
            )

        try:
            hour = int(self.hour_input.value.strip())
        except ValueError as exc:
            raise Problem.from_key("birthday.err.hour_range") from exc
        if not 0 <= hour <= 23:
            raise Problem.from_key("birthday.err.hour_range")

        ping_everyone = parse_bool_flag(self.ping_input.value)

        current_cfg = await self.panel.bot.db.config(self.panel.guild.id)
        updated_bd = replace(
            current_cfg.birthday,
            reward_mooncoin=reward,
            announce_hour=hour,
            ping_everyone=ping_everyone,
        )
        saved = await self.panel.bot.db.configure(
            self.panel.guild.id, birthday=updated_bd
        )
        await self.panel.refresh(
            interaction,
            saved,
            notice=t(
                saved.language,
                "birthday.notice.reward_saved",
                reward=reward,
                hour=f"{hour:02d}:00",
                ping=t(
                    saved.language,
                    "birthday.cfg.ping_everyone_on"
                    if ping_everyone
                    else "birthday.cfg.ping_everyone_off",
                ),
            ),
        )


class BirthdayMessageModal(MoonModal):
    def __init__(
        self,
        panel: BirthdayConfigView,
        cfg: BirthdayConfig,
        lang: str,
    ) -> None:
        super().__init__(
            title=t(lang, "birthday.modal.msg_title")[:45],
            timeout=300,
        )
        self.panel = panel
        self.outside_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.outside_text,
            placeholder="🎂 Chúc mừng sinh nhật {user}!",
            required=False,
            max_length=1500,
        )
        self.title_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.embed_title,
            placeholder="🎉 HAPPY BIRTHDAY {username}!",
            required=False,
            max_length=256,
        )
        self.desc_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.embed_description,
            style=discord.TextStyle.paragraph,
            placeholder="Chúc {user} sinh nhật vui vẻ tại **{server}**! {age_text}",
            required=False,
            max_length=3500,
        )
        self.color_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.embed_color,
            placeholder="#FFB7C5",
            required=False,
            max_length=16,
        )
        self.banner_input: discord.ui.TextInput = discord.ui.TextInput(
            default=cfg.embed_banner_url or "",
            placeholder="https://... (bỏ trống để xóa banner)",
            required=False,
            max_length=500,
        )
        for label_key, item in (
            ("birthday.modal.outside_label", self.outside_input),
            ("birthday.modal.title_label", self.title_input),
            ("birthday.modal.desc_label", self.desc_input),
            ("birthday.modal.color_label", self.color_input),
            ("birthday.modal.banner_label", self.banner_input),
        ):
            self.add_item(
                discord.ui.Label(text=t(lang, label_key)[:45], component=item)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        current_cfg = await self.panel.bot.db.config(self.panel.guild.id)
        raw_color = self.color_input.value.strip()
        color_hex = (
            validate_hex_color(raw_color)
            if raw_color
            else current_cfg.birthday.embed_color
        )
        banner_url = validate_image_url(self.banner_input.value)
        updated_bd = replace(
            current_cfg.birthday,
            outside_text=self.outside_input.value.strip(),
            embed_title=self.title_input.value.strip() or BirthdayConfig().embed_title,
            embed_description=self.desc_input.value.strip()
            or BirthdayConfig().embed_description,
            embed_color=color_hex,
            embed_banner_url=banner_url,
        )
        saved = await self.panel.bot.db.configure(
            self.panel.guild.id, birthday=updated_bd
        )
        await self.panel.refresh(
            interaction,
            saved,
            notice=t(saved.language, "birthday.notice.message_saved"),
        )


class BirthdayChannelSelect(discord.ui.ChannelSelect["BirthdayConfigView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "birthday.cfg.select_channel")[:150],
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.set_channel(interaction, self.values[0].id)


class BirthdayRoleSelect(discord.ui.RoleSelect["BirthdayConfigView"]):
    def __init__(self, lang: str) -> None:
        super().__init__(
            placeholder=t(lang, "birthday.cfg.select_role")[:150],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.set_role(interaction, self.values[0])


class BirthdayActionButton(discord.ui.Button["BirthdayConfigView"]):
    def __init__(
        self,
        action: str,
        label: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label[:80], style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class BirthdayConfigView(discord.ui.LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        owner_id: int,
        config: GuildConfig,
        *,
        notice: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.owner_id = owner_id
        self.config = config
        self.lang = config.language
        self.message: discord.Message | None = None

        cfg = config.birthday
        sample = guild.get_member(owner_id)
        accent = parse_hex_color(cfg.embed_color, fallback=V2Palette.LOVE).value

        overview_text = render_birthday_overview(
            guild, cfg, lang=self.lang, notice=notice
        )
        preview_text = render_birthday_preview(
            guild, cfg, sample_member=sample, lang=self.lang, bot=self.bot
        )
        self.full_text = f"{overview_text}\n{preview_text}"

        self.channel_select = BirthdayChannelSelect(self.lang)
        self.role_select = BirthdayRoleSelect(self.lang)
        self.toggle_button = BirthdayActionButton(
            "toggle",
            t(self.lang, "birthday.btn.toggle"),
            discord.ButtonStyle.success
            if cfg.enabled
            else discord.ButtonStyle.secondary,
        )
        self.reward_button = BirthdayActionButton(
            "reward",
            t(self.lang, "birthday.btn.reward"),
            discord.ButtonStyle.primary,
        )
        self.message_button = BirthdayActionButton(
            "message",
            t(self.lang, "birthday.btn.message"),
            discord.ButtonStyle.primary,
        )
        self.test_button = BirthdayActionButton(
            "test",
            t(self.lang, "birthday.btn.test"),
            discord.ButtonStyle.secondary,
        )

        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(overview_text),
                ComponentV2Factory.separator(),
                discord.ui.TextDisplay(preview_text),
                ComponentV2Factory.separator(),
                discord.ui.ActionRow(self.channel_select),
                discord.ui.ActionRow(self.role_select),
                discord.ui.ActionRow(
                    self.toggle_button,
                    self.reward_button,
                    self.message_button,
                    self.test_button,
                ),
                ComponentV2Factory.footer(brand=guild.name),
                accent_color=accent,
            )
        )

    async def authorize(self, interaction: discord.Interaction) -> None:
        await require_guild_owner(self.bot, self.guild, interaction.user)
        if interaction.user.id != self.owner_id:
            raise Problem.from_key("birthday.err.own_panel")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self,
        interaction: discord.Interaction,
        config: GuildConfig,
        *,
        notice: str | None = None,
    ) -> BirthdayConfigView:
        self.stop()
        updated = BirthdayConfigView(
            self.bot,
            self.guild,
            self.owner_id,
            config,
            notice=notice,
        )
        updated.message = self.message
        if interaction.response.is_done():
            await api(
                "Cập nhật bảng cấu hình Sinh nhật",
                interaction.edit_original_response(view=updated),
            )
        else:
            await api(
                "Cập nhật bảng cấu hình Sinh nhật",
                interaction.response.edit_message(view=updated),
            )
        return updated

    async def set_channel(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        await self.authorize(interaction)
        channel = self.guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise Problem.from_key("birthday.err.text_channel")
        current = await self.bot.db.config(self.guild.id)
        updated_bd = replace(current.birthday, channel_id=channel.id)
        saved = await self.bot.db.configure(self.guild.id, birthday=updated_bd)
        await self.refresh(
            interaction,
            saved,
            notice=t(
                saved.language,
                "birthday.notice.channel_saved",
                channel=channel.mention,
            ),
        )

    async def set_role(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        await self.authorize(interaction)
        if role.is_default() or role.managed or not role.is_assignable():
            raise Problem.from_key("birthday.err.invalid_role")
        me = self.guild.me
        if me is not None and role >= me.top_role:
            raise Problem.from_key("birthday.err.invalid_role")
        current = await self.bot.db.config(self.guild.id)
        updated_bd = replace(current.birthday, birthday_role_id=role.id)
        saved = await self.bot.db.configure(self.guild.id, birthday=updated_bd)
        await self.refresh(
            interaction,
            saved,
            notice=t(
                saved.language,
                "birthday.notice.role_saved",
                role=role.mention,
            ),
        )

    async def handle_action(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        await self.authorize(interaction)
        current = await self.bot.db.config(self.guild.id)
        lang = current.language
        bd = current.birthday

        if action == "toggle":
            updated_bd = replace(bd, enabled=not bd.enabled)
            saved = await self.bot.db.configure(self.guild.id, birthday=updated_bd)
            state_label = t(
                saved.language,
                "birthday.cfg.state_on"
                if updated_bd.enabled
                else "birthday.cfg.state_off",
            )
            await self.refresh(
                interaction,
                saved,
                notice=t(saved.language, "birthday.notice.toggled", state=state_label),
            )
            return

        if action == "reward":
            await api(
                "Mở hộp thoại Quà Coin & Giờ chúc",
                interaction.response.send_modal(
                    BirthdayRewardScheduleModal(self, bd, lang)
                ),
            )
            return

        if action == "message":
            await api(
                "Mở hộp thoại Sửa lời chúc & Banner",
                interaction.response.send_modal(BirthdayMessageModal(self, bd, lang)),
            )
            return

        if action == "test":
            if not bd.channel_id:
                raise Problem.from_key("birthday.err.no_channel_configured")
            channel = self.guild.get_channel(bd.channel_id)
            if not isinstance(channel, discord.TextChannel):
                raise Problem.from_key("birthday.err.text_channel")
            member = (
                interaction.user
                if isinstance(interaction.user, discord.Member)
                else self.guild.get_member(interaction.user.id)
            )
            if member is None:
                raise Problem.from_key("checks.guild_only")
            existing = await self.bot.db.user_birthday(self.guild.id, member.id)
            age: int | None = None
            if existing is not None and existing.year is not None:
                local_now = discord.utils.utcnow().astimezone(
                    resolve_timezone(bd.timezone)
                )
                age = local_now.year - existing.year
            content, embed, allowed = build_birthday_celebration_payload(
                self.guild, member, bd, age=age, lang=lang, bot=self.bot
            )
            sent = await api(
                "Gửi thử thông báo sinh nhật",
                channel.send(
                    content=content or None,
                    embed=embed,
                    allowed_mentions=allowed,
                ),
            )
            await self.refresh(
                interaction,
                current,
                notice=t(
                    lang,
                    "birthday.notice.test_sent",
                    channel=channel.mention,
                    url=getattr(sent, "jump_url", ""),
                ),
            )

    async def on_timeout(self) -> None:
        for item in self.walk_children():
            if isinstance(
                item,
                (
                    discord.ui.Button,
                    discord.ui.ChannelSelect,
                    discord.ui.RoleSelect,
                ),
            ):
                item.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng cấu hình Sinh nhật hết hạn",
                self.message.edit(view=self),
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await failure(interaction, error)
