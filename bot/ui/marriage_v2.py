from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

import discord

from bot.database.models import CoupleData, UserEconomy
from bot.services.ledger import (
    MAX_HOUSE_TIER,
    OWNER_MIN_LOVE_POINTS,
    OWNER_MIN_LOVE_STREAK,
    OWNER_RING_ID,
    OWNER_RING_NAME,
    RING_TIERS,
    house_tier_name,
    ring_display_name,
)
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    render_progress_bar,
    user_avatar_url,
)
from bot.utils.checks import is_owner_bot_user, restriction
from bot.utils.discord_io import Problem, acknowledge
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.graphics_engine import (
    attach_gallery_to_v2,
    read_user_avatar,
    render_marriage_certificate,
)
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
_avatar_url = user_avatar_url


async def is_owner_couple_ids(bot: Moonys, partner_ids: Sequence[int]) -> bool:
    for uid in partner_ids:
        if await is_owner_bot_user(bot, uid):
            return True
    return False


async def is_owner_couple_record(bot: Moonys, couple: CoupleData | None) -> bool:
    if couple is None:
        return False
    if couple.ring == OWNER_RING_ID:
        return True
    return await is_owner_couple_ids(bot, couple.partners)


async def build_marriage_certificate_file(
    guild: discord.Guild,
    couple: CoupleData,
    *,
    is_owner_couple: bool = False,
    lang: str = DEFAULT_LANGUAGE,
) -> discord.File | None:
    try:
        p1 = couple.partners[0] if couple.partners else 0
        p2 = couple.partners[1] if len(couple.partners) > 1 else 0
        m1 = guild.get_member(p1) if p1 else None
        m2 = guild.get_member(p2) if p2 else None
        av1, av2 = await asyncio.gather(read_user_avatar(m1), read_user_avatar(m2))
        name_a = getattr(m1, "display_name", None) or f"User {p1}"
        name_b = getattr(m2, "display_name", None) or f"User {p2}"
        royal_gold = is_owner_couple or couple.ring == OWNER_RING_ID
        png = await asyncio.to_thread(
            render_marriage_certificate,
            name_a,
            name_b,
            av1,
            av2,
            married_at=couple.married_at,
            cert_id=couple.id,
            love_points=couple.love_points,
            streak=couple.streak,
            home_tier=couple.tier,
            guild_name=getattr(guild, "name", "Moonys Community"),
            ring_name=ring_display_name(couple.ring, lang),
            is_royal_gold=royal_gold,
            lang=lang,
        )
        return discord.File(io.BytesIO(png), filename="marriage_certificate.png")
    except Exception:
        log.exception("Failed to render marriage certificate PNG for couple %s", couple.id)
        return None


async def load_couple_for_user(
    bot: Moonys, guild_id: int, user_id: int
) -> CoupleData:
    wallet = await bot.db.get(UserEconomy, guild_id, user_id)
    couple = (
        await bot.db.find(CoupleData, guild_id, wallet.couple)
        if wallet.couple
        else None
    )
    if not couple or user_id not in couple.partners:
        raise Problem.from_key("marriage.err.not_active")
    if await is_owner_couple_record(bot, couple) and (
        (not couple.ring_customized and couple.ring != OWNER_RING_ID)
        or couple.tier < MAX_HOUSE_TIER
        or couple.love_points < OWNER_MIN_LOVE_POINTS
        or couple.streak < OWNER_MIN_LOVE_STREAK
    ):
        synced = await bot.ledger.sync_owner_couple(guild_id, couple.id)
        if synced is not None:
            return synced
    return couple


class ProposalActionButton(discord.ui.Button["ProposalV2View"]):
    def __init__(
        self,
        decision: Literal["accept", "decline"],
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style)
        self.decision = decision

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.decide(interaction, self.decision)


class ProposalV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        proposer: discord.abc.User,
        partner: discord.abc.User,
        *,
        is_owner_couple: bool = False,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=partner.id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.proposer = proposer
        self.partner = partner
        self.is_owner_couple = is_owner_couple
        self._lock = asyncio.Lock()
        self._build_prompt()

    def _build_prompt(self) -> None:
        self.clear_items()
        controls = discord.ui.ActionRow(
            ProposalActionButton(
                "accept",
                t(self.lang, "marriage.btn_accept"),
                emoji="💍",
                style=discord.ButtonStyle.success,
            ),
            ProposalActionButton(
                "decline",
                t(self.lang, "marriage.btn_decline"),
                emoji="💔",
                style=discord.ButtonStyle.danger,
            ),
        )
        sections = [
            t(
                self.lang,
                "marriage.proposal_body",
                member=self.partner.mention,
                author=self.proposer.mention,
            )
        ]
        if self.is_owner_couple:
            sections.append(
                t(
                    self.lang,
                    "marriage.v2.owner_perks_section",
                    ring=OWNER_RING_NAME,
                    house=house_tier_name(MAX_HOUSE_TIER, self.lang),
                    tier=MAX_HOUSE_TIER,
                    max_tier=MAX_HOUSE_TIER,
                    bonus=MAX_HOUSE_TIER * 5,
                    love=OWNER_MIN_LOVE_POINTS,
                    streak=OWNER_MIN_LOVE_STREAK,
                )
            )
            subtitle = t(self.lang, "marriage.v2.owner_vip_badge")
            accent: int | V2Palette = ComponentV2Factory.GOLD
            emoji = "👑"
            footer_text = t(self.lang, "marriage.v2.owner_proposal_footer")
        else:
            subtitle = t(self.lang, "marriage.v2.proposal_subtitle")
            accent = V2Palette.LOVE
            emoji = "💌"
            footer_text = t(self.lang, "marriage.v2.proposal_footer")

        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.proposal_title"),
                emoji=emoji,
                subtitle=subtitle,
                sections=sections,
                thumbnail_url=_avatar_url(self.proposer),
                action_rows=[controls],
                accent_color=accent,
                footer_text=footer_text,
                brand=self.guild.name,
            )
        )

    async def decide(
        self,
        interaction: discord.Interaction,
        decision: Literal["accept", "decline"],
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        await acknowledge(interaction)
        async with self._lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, "MARRIAGE"
            )
            if reason:
                raise Problem(reason)
            current_lang = await guild_lang(self.bot, self.guild.id)

            if decision == "decline":
                self.done = True
                self.stop()
                self.clear_items()
                self.add_item(
                    ComponentV2Factory.build_container(
                        title=t(current_lang, "marriage.declined_title"),
                        emoji="💔",
                        sections=[
                            t(
                                current_lang,
                                "marriage.declined_body",
                                member=self.partner.mention,
                            )
                        ],
                        thumbnail_url=_avatar_url(self.partner),
                        accent_color=V2Palette.SLATE,
                        footer_text=t(current_lang, "marriage.v2.footer"),
                        brand=self.guild.name,
                    )
                )
                await ComponentV2Factory.edit_v2(interaction, self)
                return

            if self.guild.get_member(self.proposer.id) is None:
                raise Problem.from_key("marriage.err.proposer_left")
            if interaction.message is None:
                raise Problem.from_key("marriage.err.proposal_missing")
            is_owner = self.is_owner_couple or await is_owner_couple_ids(
                self.bot, (self.proposer.id, self.partner.id)
            )
            couple = await self.bot.ledger.marry(
                self.guild.id,
                self.proposer.id,
                self.partner.id,
                interaction.message.id,
                owner_privilege=is_owner,
            )
            cert_file = await build_marriage_certificate_file(
                self.guild, couple, is_owner_couple=is_owner, lang=current_lang
            )
            ring_label = ring_display_name(couple.ring, current_lang)
            sections = [
                t(
                    current_lang,
                    "marriage.v2.cert_body",
                    author=self.proposer.mention,
                    member=self.partner.mention,
                    ring=ring_label,
                    married_at=couple.married_at,
                    cert_id=couple.id,
                )
            ]
            if is_owner:
                sections.append(
                    t(
                        current_lang,
                        "marriage.v2.owner_perks_section",
                        ring=ring_label,
                        house=house_tier_name(couple.tier, current_lang),
                        tier=couple.tier,
                        max_tier=MAX_HOUSE_TIER,
                        bonus=couple.tier * 5,
                        love=couple.love_points,
                        streak=couple.streak,
                    )
                )
                cert_subtitle = (
                    f"{t(current_lang, 'marriage.v2.cert_subtitle')} • "
                    f"{t(current_lang, 'marriage.v2.owner_vip_badge')}"
                )
                cert_accent: int | V2Palette = ComponentV2Factory.GOLD
                cert_emoji = "👑"
            else:
                cert_subtitle = t(current_lang, "marriage.v2.cert_subtitle")
                cert_accent = V2Palette.LOVE
                cert_emoji = "📜"

            self.done = True
            self.stop()
            self.clear_items()
            self.add_item(
                ComponentV2Factory.build_container(
                    title=t(current_lang, "marriage.cert_title"),
                    emoji=cert_emoji,
                    subtitle=cert_subtitle,
                    sections=sections,
                    thumbnail_url=_avatar_url(self.partner),
                    accent_color=cert_accent,
                    footer_text=t(current_lang, "marriage.v2.footer"),
                    brand=self.guild.name,
                )
            )
            if cert_file is not None:
                attach_gallery_to_v2(self, "marriage_certificate.png")
            await ComponentV2Factory.edit_v2(
                interaction,
                self,
                attachments=[cert_file] if cert_file is not None else None,
            )


class HomeRingSwapButton(discord.ui.Button["HomeV2View"]):
    def __init__(self, label: str) -> None:
        super().__init__(
            label=label[:80],
            emoji="💍",
            style=discord.ButtonStyle.secondary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.open_ring_picker(interaction)


RING_EMOJI_MAP: dict[str, str] = {
    "ring": "💍",
    "silver_ring": "🥈",
    "gold_ring": "🥇",
    "diamond_ring": "💎",
    OWNER_RING_ID: "👑",
}


class RingSwapSelect(discord.ui.Select["RingSwapPickerView"]):
    def __init__(
        self,
        options: list[discord.SelectOption],
        *,
        placeholder: str,
    ) -> None:
        super().__init__(
            placeholder=placeholder[:150],
            min_values=1,
            max_values=1,
            options=options[:25],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.apply_selection(interaction, self.values[0])


class RingSwapPickerView(BaseV2LayoutView):
    def __init__(
        self,
        home_view: HomeV2View,
        caller_id: int,
        options: list[discord.SelectOption],
        *,
        home_message: discord.Message | None,
        current_ring_name: str,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 120.0,
    ) -> None:
        super().__init__(author_id=caller_id, lang=lang, timeout=timeout)
        self.home_view = home_view
        self.home_message = home_message
        self.options = options
        self.current_ring_name = current_ring_name
        self._build_picker()

    def _build_picker(self) -> None:
        self.clear_items()
        select = RingSwapSelect(
            self.options,
            placeholder=t(self.lang, "marriage.v2.ring_picker_placeholder"),
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.v2.ring_picker_title"),
                sections=[
                    t(
                        self.lang,
                        "marriage.v2.ring_picker_body",
                        current=self.current_ring_name,
                    )
                ],
                action_rows=[discord.ui.ActionRow(select)],
                accent_color=(
                    ComponentV2Factory.GOLD
                    if self.home_view.is_owner_couple
                    else V2Palette.LOVE
                ),
                footer_text=t(self.lang, "marriage.v2.footer"),
                brand=self.home_view.guild.name,
            )
        )

    async def apply_selection(
        self, interaction: discord.Interaction, selected_ring_id: str
    ) -> None:
        if self.done:
            raise Problem.from_key("buttons.choice_recorded")
        bot = self.home_view.bot
        guild = self.home_view.guild
        reason = await restriction(
            bot, interaction.user, interaction.channel, "MARRIAGE"
        )
        if reason:
            raise Problem(reason)
        await acknowledge(interaction)
        async with bot.locks.for_key(
            ("couple", guild.id, self.home_view.couple.id)
        ):
            is_owner = await is_owner_couple_ids(
                bot, self.home_view.couple.partners
            )
            updated = await bot.ledger.swap_couple_ring(
                guild.id,
                interaction.user.id,
                selected_ring_id,
                owner_privilege=is_owner,
            )
            current_lang = await guild_lang(bot, guild.id)
            new_ring_label = ring_display_name(updated.ring, current_lang)
            confirm_text = t(
                current_lang,
                "marriage.v2.ring_swap_success",
                ring=new_ring_label,
            )

            self.home_view.lang = current_lang
            self.home_view.couple = updated
            self.home_view.is_owner_couple = (
                is_owner or updated.ring == OWNER_RING_ID
            )
            self.home_view.notice = confirm_text
            cert_file = (
                await build_marriage_certificate_file(
                    guild,
                    updated,
                    is_owner_couple=self.home_view.is_owner_couple,
                    lang=current_lang,
                )
                if self.home_view.has_certificate
                else None
            )
            if self.home_view.has_certificate:
                self.home_view.has_certificate = cert_file is not None
            self.home_view._build()
            target_msg = self.home_message or self.home_view.message
            if target_msg is not None:
                try:
                    if cert_file is not None:
                        await target_msg.edit(
                            view=self.home_view, attachments=[cert_file]
                        )
                    else:
                        await target_msg.edit(view=self.home_view)
                except discord.HTTPException:
                    log.debug("Could not refresh parent /home message after ring swap")

            self.done = True
            self.stop()
            self.clear_items()
            self.add_item(
                ComponentV2Factory.build_container(
                    title=t(current_lang, "marriage.v2.ring_picker_title"),
                    sections=[confirm_text],
                    accent_color=V2Palette.SUCCESS,
                    footer_text=t(current_lang, "marriage.v2.footer"),
                    brand=guild.name,
                )
            )
            await ComponentV2Factory.edit_v2(interaction, self)


class HomeActionButton(discord.ui.Button["HomeV2View"]):
    def __init__(
        self,
        action: Literal["love", "upgrade"],
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ) -> None:
        super().__init__(
            label=label[:80], emoji=emoji, style=style, disabled=disabled
        )
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.handle_action(interaction, self.action)


class HomeV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        viewer: discord.abc.User,
        couple: CoupleData,
        *,
        notice: str | None = None,
        has_certificate: bool = False,
        is_owner_couple: bool = False,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=None, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.viewer = viewer
        self.couple = couple
        self.notice = notice
        self.has_certificate = has_certificate
        self.is_owner_couple = is_owner_couple or couple.ring == OWNER_RING_ID
        self._lock = asyncio.Lock()
        self._build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.couple.partners:
            return True
        embed = EmbedFactory.build(
            t(self.lang, "errors.action_unavailable"),
            t(self.lang, "marriage.v2.partners_only"),
            Tone.WARN,
            lang=self.lang,
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            pass
        return False

    def _build(self) -> None:
        self.clear_items()
        is_owner = self.is_owner_couple or self.couple.ring == OWNER_RING_ID
        now_ts = int(self.bot.ledger.clock())
        days = (
            max(1, (now_ts - self.couple.married_at) // 86400)
            if self.couple.married_at
            else 0
        )
        partners = " 💞 ".join(f"<@{p}>" for p in self.couple.partners)
        ring_label = ring_display_name(self.couple.ring, self.lang)
        house_name = house_tier_name(self.couple.tier, self.lang)
        love_bar = render_progress_bar(min(self.couple.streak, 10), 10)
        house_bar = render_progress_bar(
            self.couple.tier, MAX_HOUSE_TIER, width=MAX_HOUSE_TIER
        )
        next_cost = (
            t(self.lang, "marriage.v2.home_max_tier")
            if self.couple.tier >= MAX_HOUSE_TIER
            else t(
                self.lang,
                "marriage.v2.home_next_cost",
                cost=(self.couple.tier + 1) * 500,
            )
        )
        sections: list[str] = []
        if self.notice:
            sections.append(f"> 💞 {self.notice}")
        sections.extend(
            [
                t(
                    self.lang,
                    "marriage.v2.home_couple_section",
                    partners=partners,
                    ring=ring_label,
                    married_at=self.couple.married_at,
                ),
                t(
                    self.lang,
                    "marriage.v2.home_stats_section",
                    love_bar=love_bar,
                    love=self.couple.love_points,
                    streak=self.couple.streak,
                    bank=self.couple.bank,
                    house_bar=house_bar,
                    house_name=house_name,
                    tier=self.couple.tier,
                    max_tier=MAX_HOUSE_TIER,
                    bonus=self.couple.tier * 5,
                    next_cost=next_cost,
                ),
            ]
        )
        if is_owner:
            sections.append(
                t(
                    self.lang,
                    "marriage.v2.owner_home_badge",
                    bonus=self.couple.tier * 5,
                )
            )
        controls = discord.ui.ActionRow(
            HomeActionButton(
                "love",
                t(self.lang, "marriage.v2.btn_love"),
                emoji="💝",
                style=discord.ButtonStyle.primary,
            ),
            HomeActionButton(
                "upgrade",
                t(self.lang, "marriage.v2.btn_upgrade"),
                emoji="🏠",
                style=discord.ButtonStyle.success,
                disabled=self.couple.tier >= MAX_HOUSE_TIER,
            ),
            HomeRingSwapButton(t(self.lang, "marriage.v2.btn_swap_ring")),
        )
        base_subtitle = t(
            self.lang,
            "marriage.v2.home_subtitle",
            cert_id=self.couple.id,
            days=days,
        )
        subtitle = (
            f"{base_subtitle} • {t(self.lang, 'marriage.v2.owner_vip_badge')}"
            if is_owner
            else base_subtitle
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.v2.home_title"),
                subtitle=subtitle,
                sections=sections,
                thumbnail_url=_avatar_url(self.viewer),
                action_rows=[controls],
                accent_color=ComponentV2Factory.GOLD if is_owner else V2Palette.LOVE,
                footer_text=t(self.lang, "marriage.v2.footer"),
                brand=self.guild.name,
            )
        )
        if self.has_certificate:
            attach_gallery_to_v2(self, "marriage_certificate.png")

    async def handle_action(
        self, interaction: discord.Interaction, action: Literal["love", "upgrade"]
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        reason = await restriction(
            self.bot, interaction.user, interaction.channel, "MARRIAGE"
        )
        if reason:
            raise Problem(reason)
        async with self.bot.locks.for_key(("couple", self.guild.id, self.couple.id)):
            is_owner = await is_owner_couple_record(self.bot, self.couple)
            result = await self.bot.ledger.household(
                self.guild.id,
                interaction.user.id,
                action,
                owner_privilege=is_owner,
            )
            self.lang = await guild_lang(self.bot, self.guild.id)
            self.couple = await load_couple_for_user(
                self.bot, self.guild.id, interaction.user.id
            )
            self.is_owner_couple = await is_owner_couple_record(self.bot, self.couple)
            self.notice = result
            self._build()
            await ComponentV2Factory.edit_v2(interaction, self)

    async def open_ring_picker(self, interaction: discord.Interaction) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        reason = await restriction(
            self.bot, interaction.user, interaction.channel, "MARRIAGE"
        )
        if reason:
            raise Problem(reason)
        current_lang = await guild_lang(self.bot, self.guild.id)
        couple = await load_couple_for_user(
            self.bot, self.guild.id, interaction.user.id
        )
        self.couple = couple
        is_owner = await is_owner_couple_ids(self.bot, couple.partners)
        self.is_owner_couple = is_owner or couple.ring == OWNER_RING_ID
        wallet = await self.bot.db.get(
            UserEconomy, self.guild.id, interaction.user.id
        )
        current_ring_label = ring_display_name(couple.ring, current_lang)

        options: list[discord.SelectOption] = []
        if is_owner and couple.ring != OWNER_RING_ID:
            options.append(
                discord.SelectOption(
                    label="Nhẫn Owner BOT",
                    value=OWNER_RING_ID,
                    emoji="👑",
                    description=t(
                        current_lang, "marriage.v2.ring_option_owner_desc"
                    )[:100],
                )
            )
        for r_key, r_love in RING_TIERS:
            qty = int(wallet.inventory.get(r_key, 0) or 0)
            if qty > 0 and r_key != couple.ring:
                r_label = ring_display_name(r_key, current_lang)
                options.append(
                    discord.SelectOption(
                        label=r_label[:100],
                        value=r_key,
                        emoji=RING_EMOJI_MAP.get(r_key, "💍"),
                        description=t(
                            current_lang,
                            "marriage.v2.ring_option_desc",
                            qty=qty,
                            bonus=r_love,
                        )[:100],
                    )
                )

        if not options:
            empty_card = ComponentV2Factory.build_card(
                title=t(current_lang, "marriage.v2.ring_none_title"),
                sections=[
                    t(
                        current_lang,
                        "marriage.v2.ring_none_body",
                        current=current_ring_label,
                    )
                ],
                accent_color=V2Palette.BRAND,
                footer_text=t(current_lang, "marriage.v2.footer"),
                brand=self.guild.name,
            )
            await ComponentV2Factory.send_v2(
                interaction, empty_card, private=True
            )
            return

        picker = RingSwapPickerView(
            self,
            interaction.user.id,
            options,
            home_message=interaction.message or self.message,
            current_ring_name=current_ring_label,
            lang=current_lang,
        )
        await ComponentV2Factory.send_v2(interaction, picker, private=True)


class DivorceButton(discord.ui.Button["DivorceV2View"]):
    def __init__(
        self,
        decision: Literal["confirm", "cancel"],
        label: str,
        *,
        emoji: str,
        style: discord.ButtonStyle,
    ) -> None:
        super().__init__(label=label[:80], emoji=emoji, style=style)
        self.decision = decision

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.decide(interaction, self.decision)


class DivorceV2View(BaseV2LayoutView):
    def __init__(
        self,
        bot: Moonys,
        guild: discord.Guild,
        caller: discord.abc.User,
        couple: CoupleData,
        *,
        is_owner_couple: bool = False,
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=caller.id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.caller = caller
        self.couple_id = couple.id
        self.bank = couple.bank
        self.is_owner_couple = is_owner_couple or couple.ring == OWNER_RING_ID
        self._lock = asyncio.Lock()
        self._build_prompt()

    def _build_prompt(self) -> None:
        self.clear_items()
        fee = 0 if self.is_owner_couple else (self.bank + 4) // 5
        split = self.bank - fee
        controls = discord.ui.ActionRow(
            DivorceButton(
                "confirm",
                t(self.lang, "marriage.btn_divorce_confirm"),
                emoji="💔",
                style=discord.ButtonStyle.danger,
            ),
            DivorceButton(
                "cancel",
                t(self.lang, "marriage.btn_divorce_cancel"),
                emoji="💖",
                style=discord.ButtonStyle.secondary,
            ),
        )
        body_key = (
            "marriage.divorce_review_body_owner"
            if self.is_owner_couple
            else "marriage.divorce_review_body"
        )
        preview_key = (
            "marriage.v2.divorce_preview_owner"
            if self.is_owner_couple
            else "marriage.v2.divorce_preview"
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.divorce_review_title"),
                emoji="⚖️",
                subtitle=(
                    t(self.lang, "marriage.v2.owner_vip_badge")
                    if self.is_owner_couple
                    else None
                ),
                sections=[
                    t(self.lang, body_key),
                    t(
                        self.lang,
                        preview_key,
                        bank=self.bank,
                        fee=fee,
                        split=split,
                    ),
                ],
                thumbnail_url=_avatar_url(self.caller),
                action_rows=[controls],
                accent_color=(
                    ComponentV2Factory.GOLD
                    if self.is_owner_couple
                    else V2Palette.WARNING
                ),
                footer_text=t(self.lang, "marriage.v2.footer"),
                brand=self.guild.name,
            )
        )

    async def decide(
        self,
        interaction: discord.Interaction,
        decision: Literal["confirm", "cancel"],
    ) -> None:
        if interaction.message is not None:
            self.message = interaction.message
        await acknowledge(interaction)
        async with self._lock:
            if self.done:
                raise Problem.from_key("buttons.choice_recorded")
            reason = await restriction(
                self.bot, interaction.user, interaction.channel, "MARRIAGE"
            )
            if reason:
                raise Problem(reason)
            current_lang = await guild_lang(self.bot, self.guild.id)

            if decision == "cancel":
                self.done = True
                self.stop()
                self.clear_items()
                self.add_item(
                    ComponentV2Factory.build_container(
                        title=t(current_lang, "marriage.divorce_cancelled_title"),
                        emoji="💖",
                        sections=[t(current_lang, "marriage.divorce_cancelled_body")],
                        thumbnail_url=_avatar_url(self.caller),
                        accent_color=(
                            ComponentV2Factory.GOLD
                            if self.is_owner_couple
                            else V2Palette.LOVE
                        ),
                        footer_text=t(current_lang, "marriage.v2.footer"),
                        brand=self.guild.name,
                    )
                )
                await ComponentV2Factory.edit_v2(interaction, self)
                return

            async with self.bot.locks.for_key(("couple", self.guild.id, self.couple_id)):
                result = await self.bot.ledger.household(
                    self.guild.id,
                    self.caller.id,
                    "divorce",
                    expected=self.couple_id,
                    owner_privilege=self.is_owner_couple,
                )
            self.done = True
            self.stop()
            self.clear_items()
            self.add_item(
                ComponentV2Factory.build_container(
                    title=t(current_lang, "marriage.divorce_settled_title"),
                    emoji="📜",
                    sections=[result],
                    thumbnail_url=_avatar_url(self.caller),
                    accent_color=V2Palette.SLATE,
                    footer_text=t(current_lang, "marriage.v2.footer"),
                    brand=self.guild.name,
                )
            )
            await ComponentV2Factory.edit_v2(interaction, self)


def build_couple_bank_v2_card(
    guild: discord.Guild,
    member: discord.abc.User,
    action: Literal["deposit", "withdraw"],
    amount: int,
    detail: str,
    *,
    is_owner_couple: bool = False,
    ring: str | None = None,
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    is_deposit = action == "deposit"
    owner_mode = is_owner_couple or ring == OWNER_RING_ID
    title_key = (
        "marriage.v2.bank_deposit_title"
        if is_deposit
        else "marriage.v2.bank_withdraw_title"
    )
    sections = [
        t(lang, "marriage.v2.bank_amount_line", amount=amount, detail=detail)
    ]
    if owner_mode:
        sections.append(
            t(
                lang,
                "marriage.v2.owner_bank_ring_line",
                ring=ring_display_name(ring or OWNER_RING_ID, lang),
            )
        )
    accent: int | V2Palette = (
        ComponentV2Factory.GOLD
        if owner_mode
        else (V2Palette.GOLD if is_deposit else V2Palette.LOVE)
    )
    return ComponentV2Factory.build_card(
        title=t(lang, title_key),
        subtitle=t(lang, "marriage.v2.owner_vip_badge") if owner_mode else None,
        sections=sections,
        thumbnail_url=_avatar_url(member),
        accent_color=accent,
        footer_text=member.display_name,
        brand=guild.name,
        lang=lang,
    )
