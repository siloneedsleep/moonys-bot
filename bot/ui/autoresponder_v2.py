from __future__ import annotations

import re
import secrets
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol, cast

import discord
import regex

from bot.cogs.giveaway import parse_hex_color, validate_hex_color, validate_image_url
from bot.database.models import AutoResponderMatchMode, AutoResponderRule
from bot.ui.v2_factory import ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.checks import require_guild_owner
from bot.utils.discord_io import Problem, api, attempt, failure
from bot.utils.emoji_helper import resolve_emoji_shortcodes
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

VALID_MATCH_MODES: tuple[AutoResponderMatchMode, ...] = (
    "exact",
    "contains",
    "startswith",
    "regex",
)
MAX_AUTORESPONDER_RULES = 50
RULES_PER_PAGE = 25
MAX_COOLDOWN_SECONDS = 86400
_TRUTHY_TOKENS = frozenset({"yes", "y", "true", "1", "on", "bat", "bật", "co", "có"})
_FALSY_TOKENS = frozenset(
    {"no", "n", "false", "0", "off", "tat", "tắt", "khong", "không"}
)


class AutoResponderService(Protocol):
    async def get_rules(self, guild_id: int) -> list[AutoResponderRule]: ...

    async def save_rule(self, rule: AutoResponderRule) -> list[AutoResponderRule]: ...

    async def delete_rule(
        self, guild_id: int, rule_id: str
    ) -> tuple[bool, list[AutoResponderRule]]: ...


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def generate_rule_id(existing_ids: set[str]) -> str:
    for _ in range(32):
        candidate = secrets.token_hex(3)
        if candidate not in existing_ids:
            return candidate
    return secrets.token_hex(4)


def validate_match_mode(raw: str | None) -> AutoResponderMatchMode:
    cleaned = (raw or "contains").strip().lower()
    if not cleaned:
        return "contains"
    if cleaned in VALID_MATCH_MODES:
        return cast(AutoResponderMatchMode, cleaned)
    raise Problem.from_key("autores.err.invalid_mode", value=cleaned)


def validate_trigger(trigger: str, match_mode: AutoResponderMatchMode) -> str:
    cleaned = trigger.strip()
    if not 1 <= len(cleaned) <= 200:
        raise Problem.from_key("autores.err.trigger_length")
    if match_mode == "regex":
        try:
            regex.compile(cleaned, regex.IGNORECASE)
        except regex.error as exc:
            raise Problem.from_key(
                "autores.err.invalid_regex", detail=str(exc)
            ) from exc
    return cleaned


def validate_response_text(raw: str) -> str:
    cleaned = raw.strip()
    if not 1 <= len(cleaned) <= 2000:
        raise Problem.from_key("autores.err.response_length")
    return cleaned


def _parse_bool_token(raw: str, key_name: str) -> bool:
    token = raw.strip().lower()
    if token in _TRUTHY_TOKENS:
        return True
    if token in _FALSY_TOKENS:
        return False
    raise Problem.from_key(
        "autores.err.invalid_option_bool", option=key_name, value=raw
    )


def _parse_cooldown_token(raw: str) -> int:
    cleaned = raw.strip().lower().rstrip("s")
    if not cleaned.isdigit():
        raise Problem.from_key("autores.err.invalid_cooldown")
    seconds = int(cleaned)
    if not 0 <= seconds <= MAX_COOLDOWN_SECONDS:
        raise Problem.from_key("autores.err.invalid_cooldown")
    return seconds


def parse_add_options(raw: str | None) -> tuple[bool, bool, bool, int]:
    use_embed = False
    reply_to_message = True
    delete_trigger = False
    cooldown_seconds = 5
    cleaned = (raw or "").strip()
    if not cleaned:
        return use_embed, reply_to_message, delete_trigger, cooldown_seconds

    tokens = [part.strip() for part in re.split(r"[,;\n|]+", cleaned) if part.strip()]
    for token in tokens:
        if "=" in token:
            key, val = token.split("=", 1)
        elif ":" in token:
            key, val = token.split(":", 1)
        else:
            raise Problem.from_key("autores.err.invalid_options")
        k = key.strip().lower()
        v = val.strip()
        if k in ("embed", "use_embed"):
            use_embed = _parse_bool_token(v, "embed")
        elif k in ("reply", "reply_to_message"):
            reply_to_message = _parse_bool_token(v, "reply")
        elif k in ("delete", "delete_trigger", "del"):
            delete_trigger = _parse_bool_token(v, "delete")
        elif k in ("cooldown", "cd", "cooldown_seconds"):
            cooldown_seconds = _parse_cooldown_token(v)
        else:
            raise Problem.from_key("autores.err.invalid_options")
    return use_embed, reply_to_message, delete_trigger, cooldown_seconds


def parse_mode_and_cooldown(
    raw: str | None,
    default_mode: AutoResponderMatchMode,
    default_cooldown: int,
) -> tuple[AutoResponderMatchMode, int]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return default_mode, default_cooldown
    if "|" in cleaned:
        left, right = cleaned.split("|", 1)
        mode = validate_match_mode(left) if left.strip() else default_mode
        cooldown = _parse_cooldown_token(right) if right.strip() else default_cooldown
        return mode, cooldown
    if "=" in cleaned:
        mode = default_mode
        cooldown = default_cooldown
        for part in re.split(r"[,;\n]+", cleaned):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            key = k.strip().lower()
            if key in ("mode", "match_mode"):
                mode = validate_match_mode(v)
            elif key in ("cooldown", "cd", "cooldown_seconds"):
                cooldown = _parse_cooldown_token(v)
        return mode, cooldown
    if cleaned.rstrip("sS").isdigit():
        return default_mode, _parse_cooldown_token(cleaned)
    return validate_match_mode(cleaned), default_cooldown


def parse_title_and_color(
    raw: str | None, default_color: str
) -> tuple[str | None, str]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None, default_color
    if "|" in cleaned:
        left, right = cleaned.rsplit("|", 1)
        color_candidate = right.strip()
        if re.fullmatch(r"#?[0-9a-fA-F]{6}", color_candidate):
            title = left.strip()[:256] or None
            color = validate_hex_color(color_candidate, default_color)
            return title, color
    if re.fullmatch(r"#[0-9a-fA-F]{6}", cleaned):
        return None, validate_hex_color(cleaned, default_color)
    return cleaned[:256], default_color


class AddAutoResponderModal(MoonModal):
    def __init__(self, panel: AutoResponderPanelView, lang: str) -> None:
        super().__init__(title=t(lang, "autores.modal.add_title")[:45], timeout=300)
        self.panel = panel
        self.trigger_input: discord.ui.TextInput = discord.ui.TextInput(
            placeholder=t(lang, "autores.modal.trigger_placeholder"),
            required=True,
            max_length=200,
        )
        self.mode_input: discord.ui.TextInput = discord.ui.TextInput(
            default="contains",
            placeholder="exact / contains / startswith / regex",
            required=False,
            max_length=20,
        )
        self.response_input: discord.ui.TextInput = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=t(lang, "autores.modal.response_placeholder"),
            required=True,
            max_length=2000,
        )
        self.options_input: discord.ui.TextInput = discord.ui.TextInput(
            default="embed=no, reply=yes, cooldown=5",
            placeholder="embed=no, reply=yes, cooldown=5",
            required=False,
            max_length=120,
        )
        for label_key, item in (
            ("autores.modal.trigger_label", self.trigger_input),
            ("autores.modal.mode_label", self.mode_input),
            ("autores.modal.response_label", self.response_input),
            ("autores.modal.options_label", self.options_input),
        ):
            self.add_item(
                discord.ui.Label(text=t(lang, label_key)[:45], component=item)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        existing = await self.panel.service.get_rules(self.panel.guild.id)
        if len(existing) >= MAX_AUTORESPONDER_RULES:
            raise Problem.from_key(
                "autores.err.limit_reached", limit=MAX_AUTORESPONDER_RULES
            )
        mode = validate_match_mode(self.mode_input.value)
        trigger = validate_trigger(self.trigger_input.value, mode)
        response_text = validate_response_text(self.response_input.value)
        use_embed, reply_to_message, delete_trigger, cooldown = parse_add_options(
            self.options_input.value
        )
        rule_id = generate_rule_id({r.rule_id for r in existing})
        new_rule = AutoResponderRule(
            rule_id=rule_id,
            guild_id=self.panel.guild.id,
            trigger=trigger,
            match_mode=mode,
            response_text=response_text,
            use_embed=use_embed,
            reply_to_message=reply_to_message,
            delete_trigger=delete_trigger,
            cooldown_seconds=cooldown,
            enabled=True,
        )
        updated = await self.panel.service.save_rule(new_rule)
        lang = await guild_lang(self.panel.bot, self.panel.guild.id)
        self.panel.selected_rule_id = new_rule.rule_id
        self.panel.page = max(0, (len(updated) - 1) // RULES_PER_PAGE)
        await self.panel.refresh(
            interaction,
            rules=updated,
            notice=t(
                lang,
                "autores.notice.added",
                rule_id=new_rule.rule_id,
                trigger=_truncate(new_rule.trigger, 40),
            ),
        )


class EditAutoResponderModal(MoonModal):
    def __init__(
        self, panel: AutoResponderPanelView, rule: AutoResponderRule, lang: str
    ) -> None:
        super().__init__(
            title=t(lang, "autores.modal.edit_title", rule_id=rule.rule_id)[:45],
            timeout=300,
        )
        self.panel = panel
        self.rule_id = rule.rule_id

        self.trigger_input: discord.ui.TextInput = discord.ui.TextInput(
            default=rule.trigger,
            placeholder=t(lang, "autores.modal.trigger_placeholder"),
            required=True,
            max_length=200,
        )
        self.mode_cooldown_input: discord.ui.TextInput = discord.ui.TextInput(
            default=f"{rule.match_mode} | {rule.cooldown_seconds}",
            placeholder="contains | 5 (exact / contains / startswith / regex)",
            required=False,
            max_length=40,
        )
        self.response_input: discord.ui.TextInput = discord.ui.TextInput(
            default=rule.response_text,
            style=discord.TextStyle.paragraph,
            placeholder=t(lang, "autores.modal.response_placeholder"),
            required=True,
            max_length=2000,
        )
        title_color_default = (
            f"{rule.embed_title} | {rule.embed_color}"
            if rule.embed_title
            else rule.embed_color
        )
        self.embed_title_color_input: discord.ui.TextInput = discord.ui.TextInput(
            default=title_color_default,
            placeholder=t(lang, "autores.modal.embed_title_color_placeholder"),
            required=False,
            max_length=280,
        )
        self.embed_image_input: discord.ui.TextInput = discord.ui.TextInput(
            default=rule.embed_image_url or "",
            placeholder="https://example.com/banner.gif",
            required=False,
            max_length=500,
        )
        for label_key, item in (
            ("autores.modal.trigger_label", self.trigger_input),
            ("autores.modal.mode_cooldown_label", self.mode_cooldown_input),
            ("autores.modal.response_label", self.response_input),
            ("autores.modal.embed_title_color_label", self.embed_title_color_input),
            ("autores.modal.embed_image_label", self.embed_image_input),
        ):
            self.add_item(
                discord.ui.Label(text=t(lang, label_key)[:45], component=item)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        rules = await self.panel.service.get_rules(self.panel.guild.id)
        current = next((r for r in rules if r.rule_id == self.rule_id), None)
        if current is None:
            raise Problem.from_key("autores.err.rule_not_found")
        mode, cooldown = parse_mode_and_cooldown(
            self.mode_cooldown_input.value,
            current.match_mode,
            current.cooldown_seconds,
        )
        trigger = validate_trigger(self.trigger_input.value, mode)
        response_text = validate_response_text(self.response_input.value)
        embed_title, embed_color = parse_title_and_color(
            self.embed_title_color_input.value, current.embed_color
        )
        embed_image_url = validate_image_url(self.embed_image_input.value)
        edited = replace(
            current,
            trigger=trigger,
            match_mode=mode,
            response_text=response_text,
            embed_title=embed_title,
            embed_color=embed_color,
            embed_image_url=embed_image_url,
            cooldown_seconds=cooldown,
        )
        updated = await self.panel.service.save_rule(edited)
        lang = await guild_lang(self.panel.bot, self.panel.guild.id)
        await self.panel.refresh(
            interaction,
            rules=updated,
            notice=t(lang, "autores.notice.updated", rule_id=edited.rule_id),
        )


class AutoResponderRuleSelect(discord.ui.Select):
    def __init__(
        self,
        rules: list[AutoResponderRule],
        selected_id: str | None,
        lang: str,
    ) -> None:
        options: list[discord.SelectOption] = []
        for rule in rules[:RULES_PER_PAGE]:
            dot = "🟢" if rule.enabled else "🔴"
            mode_short = (
                t(lang, "autores.badge.embed_short")
                if rule.use_embed
                else t(lang, "autores.badge.text_short")
            )
            label = _truncate(f"{dot} {rule.trigger}", 100)
            desc = _truncate(
                f"ID: {rule.rule_id} • {rule.match_mode} • {mode_short} • {rule.cooldown_seconds}s",
                100,
            )
            options.append(
                discord.SelectOption(
                    label=label,
                    value=rule.rule_id,
                    description=desc,
                    default=rule.rule_id == selected_id,
                )
            )
        super().__init__(
            placeholder=t(lang, "autores.select.rule_placeholder")[:150],
            options=options,
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, AutoResponderPanelView)
        self.view.selected_rule_id = self.values[0]
        await self.view.refresh(interaction)


class AutoResponderChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, rule: AutoResponderRule, lang: str) -> None:
        defaults = [discord.Object(id=cid) for cid in rule.allowed_channel_ids[:25]]
        super().__init__(
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.forum,
                discord.ChannelType.voice,
                discord.ChannelType.stage_voice,
            ],
            placeholder=t(lang, "autores.select.channel_placeholder")[:150],
            min_values=0,
            max_values=25,
            default_values=defaults,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, AutoResponderPanelView)
        rule = self.view.selected_rule
        if rule is None:
            raise Problem.from_key("autores.err.no_rule_selected")
        channel_ids = list(dict.fromkeys(ch.id for ch in self.values))
        edited = replace(rule, allowed_channel_ids=channel_ids)
        updated = await self.view.service.save_rule(edited)
        lang = await guild_lang(self.view.bot, self.view.guild.id)
        notice_key = (
            "autores.notice.channels_updated"
            if channel_ids
            else "autores.notice.channels_all"
        )
        await self.view.refresh(
            interaction,
            rules=updated,
            notice=t(lang, notice_key, rule_id=edited.rule_id, count=len(channel_ids)),
        )


class AutoResponderButton(discord.ui.Button):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert isinstance(self.view, AutoResponderPanelView)
        await self.view.handle_action(interaction, self.action)


class AutoResponderPanelView(discord.ui.LayoutView):
    def __init__(
        self,
        bot: Moonys,
        service: AutoResponderService,
        guild: discord.Guild,
        rules: list[AutoResponderRule],
        *,
        lang: str = DEFAULT_LANGUAGE,
        selected_rule_id: str | None = None,
        page: int = 0,
        notice: str | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.service = service
        self.guild = guild
        self.rules = list(rules)
        self.lang = lang
        self.selected_rule_id = selected_rule_id or (
            self.rules[0].rule_id if self.rules else None
        )
        self.page = page
        self.notice = notice
        self.message: discord.Message | None = None
        self._build()

    @property
    def selected_rule(self) -> AutoResponderRule | None:
        if not self.selected_rule_id:
            return None
        return next((r for r in self.rules if r.rule_id == self.selected_rule_id), None)

    @property
    def full_text(self) -> str:
        return "\n".join(
            item.content
            for item in self.walk_children()
            if isinstance(item, discord.ui.TextDisplay)
        )

    def _sync_selection(self) -> None:
        if not self.rules:
            self.selected_rule_id = None
            self.page = 0
            return
        max_page = max(0, (len(self.rules) - 1) // RULES_PER_PAGE)
        self.page = max(0, min(self.page, max_page))
        if self.selected_rule is None:
            start = self.page * RULES_PER_PAGE
            self.selected_rule_id = self.rules[start].rule_id

    def _render_overview_text(self) -> str:
        enabled_count = sum(1 for r in self.rules if r.enabled)
        lines = [
            t(self.lang, "autores.panel.heading"),
            t(
                self.lang,
                "autores.panel.summary",
                total=len(self.rules),
                enabled=enabled_count,
                limit=MAX_AUTORESPONDER_RULES,
            ),
        ]
        if self.notice:
            lines.append(f"\n> {self.notice}")
        return "\n".join(lines)

    def _render_rules_list_text(self, page_rules: list[AutoResponderRule]) -> str:
        if not self.rules:
            return t(self.lang, "autores.panel.empty")
        lines: list[str] = []
        for rule in page_rules:
            pointer = "▶ " if rule.rule_id == self.selected_rule_id else "• "
            status = t(
                self.lang,
                "autores.status.on" if rule.enabled else "autores.status.off",
            )
            fmt = t(
                self.lang,
                "autores.badge.embed" if rule.use_embed else "autores.badge.text",
            )
            lines.append(
                f"{pointer}{status} `{rule.rule_id}` • **{_truncate(rule.trigger, 36)}** "
                f"• `{rule.match_mode}` • {fmt} • ⏱️ `{rule.cooldown_seconds}s`"
            )
        rendered = "\n".join(lines)
        return _truncate(rendered, 3800)

    def _render_detail_text(self, rule: AutoResponderRule) -> str:
        status = t(
            self.lang, "autores.status.on" if rule.enabled else "autores.status.off"
        )
        fmt = t(
            self.lang, "autores.badge.embed" if rule.use_embed else "autores.badge.text"
        )
        reply_label = t(
            self.lang,
            "autores.flag.on" if rule.reply_to_message else "autores.flag.off",
        )
        del_label = t(
            self.lang, "autores.flag.on" if rule.delete_trigger else "autores.flag.off"
        )
        channels_text = (
            ", ".join(f"<#{cid}>" for cid in rule.allowed_channel_ids[:10])
            if rule.allowed_channel_ids
            else t(self.lang, "autores.channels_all")
        )
        if len(rule.allowed_channel_ids) > 10:
            channels_text += f" (+{len(rule.allowed_channel_ids) - 10})"
        lines = [
            t(self.lang, "autores.detail.heading", rule_id=rule.rule_id),
            t(
                self.lang,
                "autores.detail.meta",
                status=status,
                trigger=_truncate(rule.trigger, 120),
                mode=rule.match_mode,
                fmt=fmt,
                reply=reply_label,
                delete=del_label,
                cooldown=rule.cooldown_seconds,
                channels=channels_text,
            ),
        ]
        if rule.use_embed:
            preview_title = (
                resolve_emoji_shortcodes(rule.embed_title, self.guild, bot=self.bot)
                if rule.embed_title
                else None
            )
            lines.append(
                t(
                    self.lang,
                    "autores.detail.embed_meta",
                    title=preview_title or t(self.lang, "autores.none"),
                    color=rule.embed_color,
                    image=rule.embed_image_url or t(self.lang, "autores.none"),
                )
            )
        preview_response = resolve_emoji_shortcodes(
            rule.response_text, self.guild, bot=self.bot
        )
        lines.append(
            t(
                self.lang,
                "autores.detail.response",
                text=_truncate(preview_response, 450),
            )
        )
        lines.append(t(self.lang, "autores.detail.placeholders"))
        return "\n".join(lines)

    def _build(self) -> None:
        self.clear_items()
        self._sync_selection()
        selected = self.selected_rule
        accent = (
            parse_hex_color(selected.embed_color, V2Palette.BRAND).value
            if selected is not None and selected.use_embed
            else int(V2Palette.BRAND)
        )
        start = self.page * RULES_PER_PAGE
        page_rules = self.rules[start : start + RULES_PER_PAGE]
        total_pages = max(1, (len(self.rules) + RULES_PER_PAGE - 1) // RULES_PER_PAGE)

        box: discord.ui.Container[Any] = discord.ui.Container(accent_color=accent)
        box.add_item(discord.ui.TextDisplay(self._render_overview_text()))
        box.add_item(discord.ui.TextDisplay(self._render_rules_list_text(page_rules)))
        box.add_item(ComponentV2Factory.separator())

        if selected is not None:
            box.add_item(discord.ui.TextDisplay(self._render_detail_text(selected)))
            box.add_item(ComponentV2Factory.separator())
            box.add_item(
                discord.ui.ActionRow(
                    AutoResponderRuleSelect(page_rules, selected.rule_id, self.lang)
                )
            )
            box.add_item(
                discord.ui.ActionRow(AutoResponderChannelSelect(selected, self.lang))
            )

        has_sel = selected is not None
        box.add_item(
            discord.ui.ActionRow(
                AutoResponderButton(
                    "add",
                    t(self.lang, "autores.btn.add"),
                    style=discord.ButtonStyle.success,
                ),
                AutoResponderButton(
                    "edit",
                    t(self.lang, "autores.btn.edit"),
                    style=discord.ButtonStyle.primary,
                    disabled=not has_sel,
                ),
                AutoResponderButton(
                    "toggle_enabled",
                    t(self.lang, "autores.btn.toggle_enabled"),
                    style=discord.ButtonStyle.secondary,
                    disabled=not has_sel,
                ),
                AutoResponderButton(
                    "toggle_embed",
                    t(self.lang, "autores.btn.toggle_embed"),
                    style=discord.ButtonStyle.secondary,
                    disabled=not has_sel,
                ),
                AutoResponderButton(
                    "delete",
                    t(self.lang, "autores.btn.delete"),
                    style=discord.ButtonStyle.danger,
                    disabled=not has_sel,
                ),
            )
        )

        if selected is not None or total_pages > 1:
            row2_items: list[discord.ui.Item[Any]] = []
            if selected is not None:
                reply_state = t(
                    self.lang,
                    "autores.flag.on"
                    if selected.reply_to_message
                    else "autores.flag.off",
                )
                del_state = t(
                    self.lang,
                    "autores.flag.on"
                    if selected.delete_trigger
                    else "autores.flag.off",
                )
                row2_items.append(
                    AutoResponderButton(
                        "toggle_reply",
                        t(self.lang, "autores.btn.toggle_reply", state=reply_state),
                        style=discord.ButtonStyle.secondary,
                    )
                )
                row2_items.append(
                    AutoResponderButton(
                        "toggle_delete_trigger",
                        t(
                            self.lang,
                            "autores.btn.toggle_delete_trigger",
                            state=del_state,
                        ),
                        style=discord.ButtonStyle.secondary,
                    )
                )
            if total_pages > 1:
                row2_items.append(
                    AutoResponderButton(
                        "prev_page",
                        "◀",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page <= 0,
                    )
                )
                row2_items.append(
                    AutoResponderButton(
                        "next_page",
                        "▶",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page >= total_pages - 1,
                    )
                )
            if row2_items:
                box.add_item(discord.ui.ActionRow(*row2_items))

        box.add_item(ComponentV2Factory.footer(brand=self.guild.name))
        self.add_item(box)

    async def authorize(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.guild.id != self.guild.id:
            raise Problem.from_key("checks.guild_only")
        await require_guild_owner(self.bot, self.guild, interaction.user)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        await self.authorize(interaction)
        return True

    async def refresh(
        self,
        interaction: discord.Interaction,
        *,
        rules: list[AutoResponderRule] | None = None,
        notice: str | None = None,
    ) -> None:
        self.lang = await guild_lang(self.bot, self.guild.id)
        self.rules = (
            list(rules)
            if rules is not None
            else await self.service.get_rules(self.guild.id)
        )
        self.notice = notice
        self._build()
        if interaction.response.is_done():
            await api(
                "Cập nhật bảng điều khiển Autoresponder",
                interaction.edit_original_response(view=self),
            )
        else:
            await api(
                "Cập nhật bảng điều khiển Autoresponder",
                interaction.response.edit_message(view=self),
            )

    async def handle_action(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        lang = await guild_lang(self.bot, self.guild.id)
        if action == "add":
            await api(
                "Mở hộp thoại thêm Autoresponder",
                interaction.response.send_modal(AddAutoResponderModal(self, lang)),
            )
            return
        if action == "prev_page":
            self.page = max(0, self.page - 1)
            await self.refresh(interaction)
            return
        if action == "next_page":
            self.page += 1
            await self.refresh(interaction)
            return

        rule = self.selected_rule
        if rule is None:
            raise Problem.from_key("autores.err.no_rule_selected")

        if action == "edit":
            await api(
                "Mở hộp thoại chỉnh sửa Autoresponder",
                interaction.response.send_modal(
                    EditAutoResponderModal(self, rule, lang)
                ),
            )
            return
        if action == "toggle_enabled":
            edited = replace(rule, enabled=not rule.enabled)
            updated = await self.service.save_rule(edited)
            state = t(
                lang, "autores.status.on" if edited.enabled else "autores.status.off"
            )
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(
                    lang,
                    "autores.notice.toggled_enabled",
                    rule_id=edited.rule_id,
                    state=state,
                ),
            )
            return
        if action == "toggle_embed":
            edited = replace(rule, use_embed=not rule.use_embed)
            updated = await self.service.save_rule(edited)
            fmt = t(
                lang,
                "autores.badge.embed" if edited.use_embed else "autores.badge.text",
            )
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(
                    lang,
                    "autores.notice.toggled_embed",
                    rule_id=edited.rule_id,
                    fmt=fmt,
                ),
            )
            return
        if action == "toggle_reply":
            edited = replace(rule, reply_to_message=not rule.reply_to_message)
            updated = await self.service.save_rule(edited)
            state = t(
                lang,
                "autores.flag.on" if edited.reply_to_message else "autores.flag.off",
            )
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(
                    lang,
                    "autores.notice.toggled_reply",
                    rule_id=edited.rule_id,
                    state=state,
                ),
            )
            return
        if action == "toggle_delete_trigger":
            edited = replace(rule, delete_trigger=not rule.delete_trigger)
            updated = await self.service.save_rule(edited)
            state = t(
                lang, "autores.flag.on" if edited.delete_trigger else "autores.flag.off"
            )
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(
                    lang,
                    "autores.notice.toggled_delete",
                    rule_id=edited.rule_id,
                    state=state,
                ),
            )
            return
        if action == "delete":
            deleted, updated = await self.service.delete_rule(
                self.guild.id, rule.rule_id
            )
            if not deleted:
                raise Problem.from_key("autores.err.rule_not_found")
            self.selected_rule_id = updated[0].rule_id if updated else None
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(lang, "autores.notice.deleted", rule_id=rule.rule_id),
            )

    async def on_timeout(self) -> None:
        for item in self.walk_children():
            if isinstance(
                item,
                (
                    discord.ui.Button,
                    discord.ui.Select,
                    discord.ui.ChannelSelect,
                ),
            ):
                item.disabled = True
        if self.message is not None:
            await attempt(
                "Khóa bảng Autoresponder khi hết hạn", self.message.edit(view=self)
            )

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await failure(interaction, error)
