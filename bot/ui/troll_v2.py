from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol

import discord

from bot.cogs.giveaway import validate_image_url
from bot.database.models import AutoResponderMatchMode, TrollRule
from bot.ui.autoresponder_v2 import (
    _parse_bool_token,
    _truncate,
    generate_rule_id,
    parse_mode_and_cooldown,
    validate_response_text,
    validate_trigger,
)
from bot.ui.v2_factory import BaseV2LayoutView, ComponentV2Factory, V2Palette
from bot.ui.views import MoonModal
from bot.utils.checks import is_bot_owner_id, require_guild_owner
from bot.utils.discord_io import Problem, api
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

MAX_TROLL_RULES = 50
TROLL_RULES_PER_PAGE = 25


class TrollService(Protocol):
    async def get_rules(self, guild_id: int) -> list[TrollRule]: ...

    async def save_rule(self, rule: TrollRule) -> list[TrollRule]: ...

    async def delete_rule(
        self, guild_id: int, rule_id: str
    ) -> tuple[bool, list[TrollRule]]: ...

    async def launch_raid_prank(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        *,
        actor_id: int | None = None,
    ) -> discord.Message | None: ...


def parse_troll_target_user_id(raw: str | None) -> int | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    mention = re.fullmatch(r"<@!?(\d+)>", cleaned)
    digits = mention.group(1) if mention else cleaned
    if not digits.isdigit():
        raise Problem.from_key("troll.err.invalid_target")
    uid = int(digits)
    if uid <= 0:
        raise Problem.from_key("troll.err.invalid_target")
    return uid


def parse_troll_embed_spec(
    raw: str | None,
) -> tuple[bool, bool, str | None, str | None]:
    use_embed = True
    delete_trigger = False
    embed_title: str | None = None
    embed_image_url: str | None = None
    cleaned = (raw or "").strip()
    if not cleaned:
        return use_embed, delete_trigger, embed_title, embed_image_url
    if cleaned.lower().startswith(("http://", "https://")) and "," not in cleaned:
        validated = validate_image_url(cleaned)
        return True, delete_trigger, None, validated

    tokens = [part.strip() for part in re.split(r"[,;\n|]+", cleaned) if part.strip()]
    for token in tokens:
        if "=" in token:
            key, val = token.split("=", 1)
        elif ":" in token and not token.lower().startswith(("http://", "https://")):
            key, val = token.split(":", 1)
        elif token.lower().startswith(("http://", "https://")):
            embed_image_url = validate_image_url(token)
            continue
        else:
            embed_title = _truncate(token, 256)
            continue
        k = key.strip().lower()
        v = val.strip()
        if k in ("embed", "use_embed"):
            use_embed = _parse_bool_token(v, "embed")
        elif k in ("delete", "delete_trigger", "del"):
            delete_trigger = _parse_bool_token(v, "del")
        elif k in ("title", "embed_title"):
            embed_title = _truncate(v, 256) or None
        elif k in ("img", "image", "embed_image_url", "gif", "url"):
            embed_image_url = validate_image_url(v) if v else None
        else:
            raise Problem.from_key("troll.err.invalid_options")
    return use_embed, delete_trigger, embed_title, embed_image_url


class AddTrollRuleModal(MoonModal):
    def __init__(self, panel: TrollPanelView, lang: str) -> None:
        super().__init__(title=t(lang, "troll.modal.add_title")[:45], timeout=300)
        self.panel = panel
        self.trigger_input: discord.ui.TextInput = discord.ui.TextInput(
            placeholder=t(lang, "troll.modal.trigger_ph"),
            required=True,
            max_length=200,
        )
        self.response_input: discord.ui.TextInput = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=t(lang, "troll.modal.response_ph"),
            required=True,
            max_length=1500,
        )
        self.mode_cd_input: discord.ui.TextInput = discord.ui.TextInput(
            default="contains|5",
            placeholder="contains|5 hoặc exact|0 / regex|5",
            required=False,
            max_length=40,
        )
        self.target_user_input: discord.ui.TextInput = discord.ui.TextInput(
            placeholder=t(lang, "troll.modal.target_ph"),
            required=False,
            max_length=40,
        )
        self.embed_spec_input: discord.ui.TextInput = discord.ui.TextInput(
            default="embed=yes, del=no",
            placeholder="embed=yes, del=no, title=..., img=https://...",
            required=False,
            max_length=400,
        )
        for label_key, item in (
            ("troll.modal.trigger_label", self.trigger_input),
            ("troll.modal.response_label", self.response_input),
            ("troll.modal.mode_cd_label", self.mode_cd_input),
            ("troll.modal.target_label", self.target_user_input),
            ("troll.modal.embed_label", self.embed_spec_input),
        ):
            self.add_item(
                discord.ui.Label(text=t(lang, label_key)[:45], component=item)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.panel.authorize(interaction)
        existing = await self.panel.service.get_rules(self.panel.guild.id)
        if len(existing) >= MAX_TROLL_RULES:
            raise Problem.from_key("troll.err.limit_reached", limit=MAX_TROLL_RULES)
        mode: AutoResponderMatchMode
        mode, cooldown = parse_mode_and_cooldown(
            self.mode_cd_input.value, "contains", 5
        )
        trigger = validate_trigger(self.trigger_input.value, mode)
        response_text = validate_response_text(self.response_input.value)[:1500]
        target_user_id = parse_troll_target_user_id(self.target_user_input.value)
        use_embed, delete_trigger, embed_title, embed_image_url = (
            parse_troll_embed_spec(self.embed_spec_input.value)
        )
        rule_id = generate_rule_id({r.rule_id for r in existing})
        new_rule = TrollRule(
            rule_id=rule_id,
            guild_id=self.panel.guild.id,
            trigger=trigger,
            match_mode=mode,
            response_text=response_text,
            use_embed=use_embed,
            embed_title=embed_title,
            embed_image_url=embed_image_url,
            delete_trigger=delete_trigger,
            cooldown_seconds=cooldown,
            enabled=True,
            target_user_id=target_user_id,
        )
        updated = await self.panel.service.save_rule(new_rule)
        lang = await guild_lang(self.panel.bot, self.panel.guild.id)
        self.panel.selected_rule_id = new_rule.rule_id
        self.panel.page = max(0, (len(updated) - 1) // TROLL_RULES_PER_PAGE)
        notice_key = (
            "troll.notice.added_papa"
            if is_bot_owner_id(interaction.user.id, bot=self.panel.bot)
            else "troll.notice.added"
        )
        await self.panel.refresh(
            interaction,
            rules=updated,
            notice=t(
                lang,
                notice_key,
                rule_id=new_rule.rule_id,
                trigger=_truncate(new_rule.trigger, 40),
            ),
        )


class TrollRuleSelect(discord.ui.Select["TrollPanelView"]):
    def __init__(
        self,
        rules: list[TrollRule],
        selected_id: str | None,
        lang: str,
    ) -> None:
        options: list[discord.SelectOption] = []
        for rule in rules[:TROLL_RULES_PER_PAGE]:
            status = "🟢" if rule.enabled else "⚫"
            victim = (
                f"UID:{rule.target_user_id}"
                if rule.target_user_id
                else t(lang, "troll.target_all")
            )
            label = f"{status} #{rule.rule_id} · {_truncate(rule.trigger, 48)}"
            desc = f"{rule.match_mode} · cd {rule.cooldown_seconds}s · {victim}"
            options.append(
                discord.SelectOption(
                    label=label[:100],
                    value=rule.rule_id,
                    description=desc[:100],
                    default=rule.rule_id == selected_id,
                )
            )
        super().__init__(
            placeholder=t(lang, "troll.select.placeholder")[:150],
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.selected_rule_id = self.values[0]
        await self.view.refresh(interaction)


class TrollButton(discord.ui.Button["TrollPanelView"]):
    def __init__(
        self,
        action: str,
        label: str,
        *,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(label=label[:80], style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class TrollPanelView(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        service: TrollService,
        guild: discord.Guild,
        rules: list[TrollRule],
        *,
        author_id: int,
        lang: str = DEFAULT_LANGUAGE,
        selected_rule_id: str | None = None,
        page: int = 0,
        notice: str | None = None,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=300.0)
        self.bot = bot
        self.service = service
        self.guild = guild
        self.rules = list(rules)
        self.selected_rule_id = selected_rule_id
        self.page = max(0, page)
        self.notice = notice
        self._build()

    @property
    def selected_rule(self) -> TrollRule | None:
        if not self.rules:
            return None
        for rule in self.rules:
            if rule.rule_id == self.selected_rule_id:
                return rule
        return self.rules[0]

    def _build(self) -> None:
        self.clear_items()
        is_papa = is_bot_owner_id(self.author_id, bot=self.bot)
        total_rules = len(self.rules)
        enabled_count = sum(1 for r in self.rules if r.enabled)
        total_pages = max(
            1, (total_rules + TROLL_RULES_PER_PAGE - 1) // TROLL_RULES_PER_PAGE
        )
        self.page = max(0, min(self.page, total_pages - 1))
        start_idx = self.page * TROLL_RULES_PER_PAGE
        page_rules = self.rules[start_idx : start_idx + TROLL_RULES_PER_PAGE]
        selected = self.selected_rule
        if selected is not None:
            self.selected_rule_id = selected.rule_id

        greet = (
            t(self.lang, "troll.panel.papa_greeting")
            if is_papa
            else t(self.lang, "troll.panel.owner_greeting")
        )
        summary = (
            f"{greet}\n"
            + t(
                self.lang,
                "troll.panel.summary",
                active=enabled_count,
                total=total_rules,
                limit=MAX_TROLL_RULES,
            )
        )

        sections: list[str] = [summary]
        if self.notice:
            sections.append(f"**📢 {self.notice}**")

        if page_rules:
            lines: list[str] = []
            for rule in page_rules[:10]:
                icon = "🟢" if rule.enabled else "⚫"
                target_tag = (
                    f"<@{rule.target_user_id}>"
                    if rule.target_user_id
                    else t(self.lang, "troll.target_all")
                )
                marker = "👉 " if selected and selected.rule_id == rule.rule_id else ""
                lines.append(
                    f"{marker}{icon} `{rule.rule_id}` · `{rule.match_mode}` · **{_truncate(rule.trigger, 28)}** → {target_tag}"
                )
            if len(page_rules) > 10:
                lines.append(
                    t(self.lang, "troll.panel.more_rules", count=len(page_rules) - 10)
                )
            sections.append("\n".join(lines))
        else:
            sections.append(t(self.lang, "troll.panel.empty"))

        if selected is not None:
            target_desc = (
                f"<@{selected.target_user_id}>"
                if selected.target_user_id
                else t(self.lang, "troll.target_all")
            )
            detail_lines = [
                t(
                    self.lang,
                    "troll.panel.selected_header",
                    rule_id=selected.rule_id,
                    mode=selected.match_mode,
                    cooldown=selected.cooldown_seconds,
                    target=target_desc,
                ),
                f"• **Trigger:** `{_truncate(selected.trigger, 80)}`",
                f"• **Phản hồi:** {_truncate(selected.response_text, 160)}",
                f"• **Embed:** `{'Bật' if selected.use_embed else 'Tắt'}` · **Xóa gốc:** `{'Có' if selected.delete_trigger else 'Không'}`",
            ]
            sections.append("\n".join(detail_lines))

        action_rows: list[discord.ui.ActionRow[Any]] = []
        if page_rules:
            action_rows.append(
                discord.ui.ActionRow(
                    TrollRuleSelect(
                        page_rules,
                        selected.rule_id if selected else None,
                        self.lang,
                    )
                )
            )

        toggle_label = t(
            self.lang,
            "troll.btn.turn_off" if (selected and selected.enabled) else "troll.btn.turn_on",
        )
        action_rows.append(
            discord.ui.ActionRow(
                TrollButton(
                    "add",
                    t(self.lang, "troll.btn.add"),
                    style=discord.ButtonStyle.success,
                    disabled=total_rules >= MAX_TROLL_RULES,
                ),
                TrollButton(
                    "toggle_enabled",
                    toggle_label,
                    style=discord.ButtonStyle.primary,
                    disabled=selected is None,
                ),
                TrollButton(
                    "delete",
                    t(self.lang, "troll.btn.delete"),
                    style=discord.ButtonStyle.danger,
                    disabled=selected is None,
                ),
                TrollButton(
                    "run_raid",
                    t(self.lang, "troll.btn.run_raid"),
                    style=discord.ButtonStyle.danger,
                ),
            )
        )

        if total_pages > 1:
            action_rows.append(
                discord.ui.ActionRow(
                    TrollButton(
                        "prev_page",
                        "◀",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page <= 0,
                    ),
                    TrollButton(
                        "next_page",
                        "▶",
                        style=discord.ButtonStyle.secondary,
                        disabled=self.page >= total_pages - 1,
                    ),
                )
            )

        box = ComponentV2Factory.build_container(
            title=t(self.lang, "troll.panel.title"),
            sections=sections,
            action_rows=action_rows,
            accent_color=V2Palette.DANGER,
            brand=self.guild.name,
        )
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
        rules: list[TrollRule] | None = None,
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
                "Cập nhật bảng điều khiển Troll",
                interaction.edit_original_response(view=self),
            )
        else:
            await api(
                "Cập nhật bảng điều khiển Troll",
                interaction.response.edit_message(view=self),
            )

    async def handle_action(
        self, interaction: discord.Interaction, action: str
    ) -> None:
        lang = await guild_lang(self.bot, self.guild.id)
        if action == "add":
            await api(
                "Mở hộp thoại thêm Troll Rule",
                interaction.response.send_modal(AddTrollRuleModal(self, lang)),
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
        if action == "run_raid":
            channel = interaction.channel
            if not isinstance(channel, discord.abc.Messageable):
                raise Problem.from_key("checks.guild_only")
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)
            msg_key = (
                "troll.raid.launched_papa"
                if is_bot_owner_id(interaction.user.id, bot=self.bot)
                else "troll.raid.launched"
            )
            await interaction.followup.send(
                view=ComponentV2Factory.build_card(
                    title=t(lang, "troll.panel.title"),
                    sections=[t(lang, msg_key)],
                    accent_color=V2Palette.SUCCESS,
                    lang=lang,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.service.launch_raid_prank(
                self.guild, channel, actor_id=interaction.user.id
            )
            return

        rule = self.selected_rule
        if rule is None:
            raise Problem.from_key("troll.err.no_rule_selected")

        if action == "toggle_enabled":
            edited = replace(rule, enabled=not rule.enabled)
            updated = await self.service.save_rule(edited)
            state_txt = "🟢 Bật" if edited.enabled else "⚫ Tắt"
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(
                    lang,
                    "troll.notice.toggled",
                    rule_id=edited.rule_id,
                    state=state_txt,
                ),
            )
            return

        if action == "delete":
            deleted, updated = await self.service.delete_rule(
                self.guild.id, rule.rule_id
            )
            if not deleted:
                raise Problem.from_key("troll.err.no_rule_selected")
            self.selected_rule_id = updated[0].rule_id if updated else None
            await self.refresh(
                interaction,
                rules=updated,
                notice=t(lang, "troll.notice.deleted", rule_id=rule.rule_id),
            )
