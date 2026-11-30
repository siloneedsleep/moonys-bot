from __future__ import annotations

import asyncio
import io
import logging
from typing import TYPE_CHECKING, Literal

import discord

from bot.database.models import CoupleData, UserEconomy
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    render_progress_bar,
    user_avatar_url,
)
from bot.utils.checks import restriction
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


async def build_marriage_certificate_file(
    guild: discord.Guild,
    couple: CoupleData,
    *,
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
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=partner.id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.proposer = proposer
        self.partner = partner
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
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.proposal_title"),
                emoji="💌",
                subtitle=t(self.lang, "marriage.v2.proposal_subtitle"),
                sections=[
                    t(
                        self.lang,
                        "marriage.proposal_body",
                        member=self.partner.mention,
                        author=self.proposer.mention,
                    )
                ],
                thumbnail_url=_avatar_url(self.proposer),
                action_rows=[controls],
                accent_color=V2Palette.LOVE,
                footer_text=t(self.lang, "marriage.v2.proposal_footer"),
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
            couple = await self.bot.ledger.marry(
                self.guild.id,
                self.proposer.id,
                self.partner.id,
                interaction.message.id,
            )
            cert_file = await build_marriage_certificate_file(
                self.guild, couple, lang=current_lang
            )
            self.done = True
            self.stop()
            self.clear_items()
            self.add_item(
                ComponentV2Factory.build_container(
                    title=t(current_lang, "marriage.cert_title"),
                    emoji="📜",
                    subtitle=t(current_lang, "marriage.v2.cert_subtitle"),
                    sections=[
                        t(
                            current_lang,
                            "marriage.v2.cert_body",
                            author=self.proposer.mention,
                            member=self.partner.mention,
                            married_at=couple.married_at,
                            cert_id=couple.id,
                        )
                    ],
                    thumbnail_url=_avatar_url(self.partner),
                    accent_color=V2Palette.LOVE,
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
        now_ts = int(self.bot.ledger.clock())
        days = (
            max(1, (now_ts - self.couple.married_at) // 86400)
            if self.couple.married_at
            else 0
        )
        partners = " 💞 ".join(f"<@{p}>" for p in self.couple.partners)
        love_bar = render_progress_bar(min(self.couple.streak, 10), 10)
        house_bar = render_progress_bar(self.couple.tier, 5, width=5)
        next_cost = (
            t(self.lang, "marriage.v2.home_max_tier")
            if self.couple.tier >= 5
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
                    tier=self.couple.tier,
                    bonus=self.couple.tier * 5,
                    next_cost=next_cost,
                ),
            ]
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
                disabled=self.couple.tier >= 5,
            ),
        )
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.v2.home_title"),
                subtitle=t(
                    self.lang,
                    "marriage.v2.home_subtitle",
                    cert_id=self.couple.id,
                    days=days,
                ),
                sections=sections,
                thumbnail_url=_avatar_url(self.viewer),
                action_rows=[controls],
                accent_color=V2Palette.LOVE,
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
            result = await self.bot.ledger.household(
                self.guild.id, interaction.user.id, action
            )
            self.lang = await guild_lang(self.bot, self.guild.id)
            self.couple = await load_couple_for_user(
                self.bot, self.guild.id, interaction.user.id
            )
            self.notice = result
            self._build()
            await ComponentV2Factory.edit_v2(interaction, self)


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
        lang: str = DEFAULT_LANGUAGE,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(author_id=caller.id, lang=lang, timeout=timeout)
        self.bot = bot
        self.guild = guild
        self.caller = caller
        self.couple_id = couple.id
        self.bank = couple.bank
        self._lock = asyncio.Lock()
        self._build_prompt()

    def _build_prompt(self) -> None:
        self.clear_items()
        fee = (self.bank + 4) // 5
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
        self.add_item(
            ComponentV2Factory.build_container(
                title=t(self.lang, "marriage.divorce_review_title"),
                emoji="⚖️",
                sections=[
                    t(self.lang, "marriage.divorce_review_body"),
                    t(
                        self.lang,
                        "marriage.v2.divorce_preview",
                        bank=self.bank,
                        fee=fee,
                        split=split,
                    ),
                ],
                thumbnail_url=_avatar_url(self.caller),
                action_rows=[controls],
                accent_color=V2Palette.WARNING,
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
                        accent_color=V2Palette.LOVE,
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
    lang: str = DEFAULT_LANGUAGE,
) -> BaseV2LayoutView:
    is_deposit = action == "deposit"
    title_key = (
        "marriage.v2.bank_deposit_title"
        if is_deposit
        else "marriage.v2.bank_withdraw_title"
    )
    return ComponentV2Factory.build_card(
        title=t(lang, title_key),
        sections=[
            t(lang, "marriage.v2.bank_amount_line", amount=amount, detail=detail)
        ],
        thumbnail_url=_avatar_url(member),
        accent_color=V2Palette.GOLD if is_deposit else V2Palette.LOVE,
        footer_text=member.display_name,
        brand=guild.name,
        lang=lang,
    )
