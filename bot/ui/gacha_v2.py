from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import discord

from bot.config import ALLOWED_GUILD_ID
from bot.database.models import (
    GachaConfig,
    GachaInventoryItem,
    GachaPayoutClaim,
    GachaRedeemKey,
    UserEconomy,
)
from bot.economy.engine import format_mooncoin_balance
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
    private_notice,
    user_avatar_url,
)
from bot.utils.checks import is_owner_equivalent
from bot.utils.i18n import DEFAULT_LANGUAGE, t

if TYPE_CHECKING:
    from bot.cogs.gacha import Gacha, GachaPullOutcome
    from bot.main import Moonys

WEB_REDEEM_BASE_URL = "https://siloneedsleep.xyz/moonys/redeem"


class _ActionButton(discord.ui.Button[Any]):
    def __init__(
        self,
        *,
        style: discord.ButtonStyle,
        label: str,
        handler: Callable[[discord.Interaction], Awaitable[None]],
        disabled: bool = False,
    ) -> None:
        super().__init__(style=style, label=label, disabled=disabled)
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction)


class _StringSelect(discord.ui.Select[Any]):
    def __init__(
        self,
        *,
        placeholder: str,
        options: list[discord.SelectOption],
        handler: Callable[[discord.Interaction, list[str]], Awaitable[None]],
    ) -> None:
        super().__init__(placeholder=placeholder, options=options)
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._handler(interaction, list(self.values))


class _ChannelPicker(discord.ui.ChannelSelect[Any]):
    def __init__(
        self,
        *,
        placeholder: str,
        handler: Callable[[discord.Interaction, int | None], Awaitable[None]],
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=1,
        )
        self._handler = handler

    async def callback(self, interaction: discord.Interaction) -> None:
        cid = int(self.values[0].id) if self.values else None
        await self._handler(interaction, cid)


def format_tier_pool_summary(
    tier_spec: dict[str, Any],
    *,
    vnd_stock_remaining: int,
) -> str:
    entries = tier_spec.get("entries") or []
    total_weight = sum(max(0.0, float(e.get("weight", 0.0) or 0.0)) for e in entries)
    if total_weight <= 0:
        return "• Chưa có bảng tỉ lệ."
    lines: list[str] = []
    for entry in entries:
        weight = max(0.0, float(entry.get("weight", 0.0) or 0.0))
        if weight <= 0:
            continue
        pct = (weight / total_weight) * 100.0
        pct_str = f"{pct:.1f}".rstrip("0").rstrip(".")
        label = str(entry.get("label") or entry.get("id") or "Phần thưởng")
        kind = entry.get("kind")
        is_jackpot = bool(entry.get("is_jackpot"))
        icon = "🌟" if is_jackpot else ("💨" if kind is None else "🎁")
        extra = ""
        if entry.get("item_type") == "vnd_card":
            if vnd_stock_remaining > 0:
                extra = f" *(Còn `{vnd_stock_remaining}` suất)*"
            else:
                extra = " *(Hết quỹ → Tự chuyển sang Thẻ OwO Random VIP)*"
        lines.append(f"• `{pct_str}%` {icon} **{label}**{extra}")
    return "\n".join(lines)


def build_gacha_redeem_key_view(
    key: GachaRedeemKey,
    *,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys Gacha",
) -> BaseV2LayoutView:
    exp_ts = int(key.expires_at.timestamp())
    reward_kind_label = (
        "💵 Thẻ Tiền Mặt 10,000 VND"
        if key.key_type == "vnd"
        else f"💳 {key.title}"
    )
    pool_preview = ", ".join(
        f"{p.get('label')} ({float(p.get('weight', 0)):g}%)"
        for p in key.reward_pool[:6]
    )
    test_tag = (
        "\n🧪 **Chế độ Test Owner:** `Bật` *(Không trừ quỹ VND & không ping trao giải)*"
        if key.is_test_mode
        else ""
    )
    body = (
        f"🔑 **Mã đổi thưởng (Copy bên dưới):**\n"
        f"```\n{key.code}\n```\n"
        f"🎁 **Loại phần thưởng:** {reward_kind_label}\n"
        f"🏛️ **Nguồn gốc:** Bậc {key.source_tier} — {key.tier_label}\n"
        f"🎡 **Bảng vòng quay Web:** {pool_preview or key.title}\n"
        f"⏳ **Hạn sử dụng (7 ngày):** <t:{exp_ts}:F> (<t:{exp_ts}:R>)"
        f"{test_tag}\n\n"
        f"⚠️ *Tuyệt đối không chia sẻ mã này cho người khác. Mỗi mã chỉ quay đổi thưởng 1 lần duy nhất trên Web!*"
    )
    url = f"{WEB_REDEEM_BASE_URL}?key={key.code}"
    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(
        discord.ui.Button(
            style=discord.ButtonStyle.link,
            label=t(lang, "gacha.btn_open_web"),
            url=url,
        )
    )
    return ComponentV2Factory.build_card(
        title=t(lang, "gacha.key_card_title"),
        emoji="🔑",
        sections=[body],
        action_rows=[row],
        accent_color=V2Palette.GOLD if key.key_type == "vnd" else V2Palette.BRAND,
        footer_text=t(lang, "gacha.key_card_footer"),
        brand=brand,
        lang=lang,
    )


class PrivateKeyRevealView(BaseV2LayoutView):
    def __init__(
        self,
        *,
        author_id: int,
        key: GachaRedeemKey,
        lang: str = DEFAULT_LANGUAGE,
        brand: str = "Moonys Gacha",
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=300.0)
        self.redeem_key = key
        self.brand = brand
        btn = _ActionButton(
            style=discord.ButtonStyle.primary,
            label="🔒 Xem Key Đổi Thưởng Của Tôi",
            handler=self._on_reveal,
        )
        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(btn)
        container = ComponentV2Factory.build_container(
            title=t(lang, "gacha.dm_fallback_title"),
            emoji="🔐",
            sections=[t(lang, "gacha.dm_fallback_body")],
            action_rows=[row],
            accent_color=V2Palette.WARNING,
            footer_text=t(lang, "gacha.key_card_footer"),
            brand=brand,
        )
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is not None and interaction.user.id != self.author_id:
            await private_notice(
                interaction, t(self.lang, "v2.err.owner_only"), danger=True
            )
            return False
        return True

    async def _on_reveal(self, interaction: discord.Interaction) -> None:
        key_view = build_gacha_redeem_key_view(
            self.redeem_key, lang=self.lang, brand=self.brand
        )
        await interaction.response.send_message(
            view=key_view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def build_payout_claim_card(
    claim: GachaPayoutClaim,
    *,
    owner_ping_ids: list[int] | None = None,
    lang: str = DEFAULT_LANGUAGE,
    brand: str = "Moonys Gacha Web",
) -> BaseV2LayoutView:
    outside = ""
    if owner_ping_ids:
        mentions = " ".join(f"<@{oid}>" for oid in owner_ping_ids)
        outside = f"🔔 {mentions} — Có thành viên vừa quay trúng thưởng Gacha Web!"

    unit = "VND" if claim.key_type == "vnd" else "OwO"
    prize_display = (
        claim.prize_label
        if unit.lower() in claim.prize_label.lower()
        else f"{claim.prize_amount:,} {unit}"
    )
    created_ts = int(claim.created_at.timestamp())
    if claim.payout_status == "paid":
        paid_ts = int((claim.paid_at or datetime.now(UTC)).timestamp())
        payer = f"<@{claim.paid_by}>" if claim.paid_by else "Owner"
        status_line = f"✅ **Đã trao giải** bởi {payer} lúc <t:{paid_ts}:F>"
        accent = V2Palette.SUCCESS
    else:
        status_line = (
            "⏳ **Chờ trao giải** *(Nhấn nút bên dưới sau khi chuyển OwO / VND)*"
        )
        accent = V2Palette.GOLD if claim.key_type == "vnd" else V2Palette.BRAND

    body = (
        f"👤 **Người trúng:** <@{claim.user_id}> (`{claim.username}` • {claim.display_name})\n"
        f"🔑 **Mã Key:** `{claim.code}`\n"
        f"🏛️ **Hũ gốc:** Bậc {claim.source_tier} — {claim.tier_label}\n"
        f"🏆 **Giải thưởng trúng:** **{prize_display}** (`{claim.prize_amount:,} {unit}`)\n"
        f"🕒 **Thời điểm quay Web:** <t:{created_ts}:F>\n"
        f"📌 **Trạng thái:** {status_line}"
    )

    btn = GachaPayoutPaidButton(
        claim.claim_id,
        paid=(claim.payout_status == "paid"),
    )
    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow(btn)
    return ComponentV2Factory.build_card(
        title="🎉 THÔNG BÁO TRÚNG THƯỞNG GACHA WEB",
        sections=[body],
        action_rows=[row],
        accent_color=accent,
        outside_text=outside or None,
        footer_text=f"Claim ID: {claim.claim_id}",
        brand=brand,
        timeout=None,
        lang=lang,
    )


class GachaPayoutPaidButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^gacha:paid:(?P<claim_id>[A-Za-z0-9_-]{4,64})$",
):
    def __init__(self, claim_id: str, *, paid: bool = False) -> None:
        self.claim_id = str(claim_id).strip()
        button: discord.ui.Button[Any] = discord.ui.Button(
            label="✅ Đã Trao Giải" if paid else "✅ Đánh Dấu Đã Trao",
            style=discord.ButtonStyle.secondary if paid else discord.ButtonStyle.success,
            custom_id=f"gacha:paid:{self.claim_id}",
            disabled=paid,
        )
        super().__init__(button)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> GachaPayoutPaidButton:
        paid = isinstance(item, discord.ui.Button) and bool(item.disabled)
        return cls(match.group("claim_id"), paid=paid)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        existing = await bot.db.get_gacha_payout_claim(self.claim_id)
        target_guild_id = (
            existing.guild_id if existing is not None else ALLOWED_GUILD_ID
        )
        guild = (
            interaction.guild
            or bot.get_guild(target_guild_id)
            or bot.get_guild(ALLOWED_GUILD_ID)
        )
        if not await is_owner_equivalent(bot, guild, interaction.user):
            await private_notice(
                interaction,
                "Chỉ **Owner BOT** hoặc **Owner Server** mới được xác nhận đã trao giải.",
                danger=True,
            )
            return
        if existing is None:
            await private_notice(
                interaction,
                f"Không tìm thấy hồ sơ trúng thưởng `{self.claim_id}` trong cơ sở dữ liệu.",
                danger=True,
            )
            return

        updated, newly_paid = await bot.db.mark_gacha_payout_paid(
            self.claim_id,
            paid_by=interaction.user.id,
            paid_at=datetime.now(UTC),
        )
        if updated is None:
            await private_notice(
                interaction,
                f"Không thể cập nhật hồ sơ `{self.claim_id}`.",
                danger=True,
            )
            return

        new_view = build_payout_claim_card(
            updated,
            owner_ping_ids=None,
            brand=guild.name if guild is not None else "Moonys Gacha Web",
        )
        await interaction.response.edit_message(
            view=new_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if not newly_paid:
            payer = f"<@{updated.paid_by}>" if updated.paid_by else "Owner"
            await private_notice(
                interaction,
                f"Giải thưởng `{updated.code}` đã được {payer} đánh dấu trao trước đó.",
                danger=False,
            )


class GachaHubView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Gacha,
        *,
        guild: discord.Guild,
        user: discord.abc.User,
        config: GachaConfig,
        wallet: UserEconomy,
        inventory: list[GachaInventoryItem],
        selected_tier: int = 1,
        last_outcomes: list[GachaPullOutcome] | None = None,
        is_owner: bool = False,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=user.id, lang=lang, timeout=240.0)
        self.cog = cog
        self.guild = guild
        self.user = user
        self.config = config
        self.wallet = wallet
        self.inventory = inventory
        self.selected_tier = max(1, min(5, int(selected_tier)))
        self.last_outcomes = last_outcomes
        self.is_owner = is_owner
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is not None and interaction.user.id != self.author_id:
            await private_notice(
                interaction, t(self.lang, "v2.err.owner_only"), danger=True
            )
            return False
        return True

    def _ticket_count(self, ticket_item_id: str) -> int:
        for item in self.inventory:
            if item.item_id == ticket_item_id:
                return item.quantity
        return 0

    def _rebuild(self) -> None:
        self.clear_items()
        tier_spec = self.config.get_tier(self.selected_tier)
        tier_num = int(tier_spec.get("tier", self.selected_tier))
        tier_name = str(tier_spec.get("name", f"Bậc {tier_num}"))
        tier_emoji = str(tier_spec.get("emoji", "🎰"))
        price = max(0, int(tier_spec.get("price", 50_000)))
        ticket_id = str(tier_spec.get("ticket_item_id") or f"ticket_tier_{tier_num}")
        free_tickets = self._ticket_count(ticket_id)

        is_inf = bool(self.wallet.infinite_balance or self.is_owner)
        bal_str = format_mooncoin_balance(self.wallet.wallet, is_inf)
        ticket_str = "∞" if self.is_owner else f"{free_tickets:,}"
        header_summary = (
            f"💰 **Ví của bạn:** `{bal_str}` • 🎫 **Vé Bậc {tier_num} miễn phí:** `{ticket_str}`\n"
            f"🏷️ **Giá quay:** `{price:,} MC / lượt` *(Quay x10: `{price * 10:,} MC` — Tự ưu tiên trừ vé miễn phí trước)*"
        )
        if is_inf:
            header_summary += (
                "\n🧪 **Chế độ Owner Vô Cực (`∞`):** Miễn phí vé quay cả 5 hũ, không trừ quỹ VND & Key tạo ra gắn cờ `Test Mode`."
            )

        pool_block = (
            f"### {tier_emoji} Bậc {tier_num} — {tier_name}\n"
            + format_tier_pool_summary(
                tier_spec,
                vnd_stock_remaining=self.config.vnd_stock_remaining,
            )
        )

        sections: list[str] = [header_summary, pool_block]
        if self.last_outcomes:
            result_lines = [
                f"**🎉 KẾT QUẢ QUAY BẬC {tier_num} ({len(self.last_outcomes)} LƯỢT):**"
            ]
            for idx, out in enumerate(self.last_outcomes, 1):
                prefix = f"`#{idx:02d}`" if len(self.last_outcomes) > 1 else "▸"
                result_lines.append(f"{prefix} {out.summary_line}")
            result_lines.append(
                "💡 *Thẻ OwO / Thẻ VND 10k được cất vào `/inventory` (`mtui`) — dùng `/use` (`muse`) để lấy Key quay Web!*"
            )
            sections.append("\n".join(result_lines))

        select_options: list[discord.SelectOption] = []
        for spec in self.config.tiers:
            t_num = int(spec.get("tier", 1))
            t_name = str(spec.get("name", f"Bậc {t_num}"))
            t_emoji = str(spec.get("emoji", "🎰"))
            t_price = max(0, int(spec.get("price", 0)))
            select_options.append(
                discord.SelectOption(
                    label=f"Bậc {t_num} — {t_name}",
                    value=str(t_num),
                    description=f"Giá: {t_price:,} MoonCoin / lượt",
                    emoji=t_emoji,
                    default=(t_num == tier_num),
                )
            )

        tier_select = _StringSelect(
            placeholder="Chọn Hũ Gacha (Bậc 1 – Bậc 5)...",
            options=select_options,
            handler=self._on_select_tier,
        )
        btn_x1 = _ActionButton(
            style=discord.ButtonStyle.primary,
            label="🎰 Quay x1",
            handler=self._on_pull_x1,
        )
        btn_x10 = _ActionButton(
            style=discord.ButtonStyle.success,
            label="🔥 Quay x10",
            handler=self._on_pull_x10,
        )
        btn_bag = _ActionButton(
            style=discord.ButtonStyle.secondary,
            label="🎒 Túi Gacha",
            handler=self._on_open_bag,
        )

        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(tier_select),
            discord.ui.ActionRow(btn_x1, btn_x10, btn_bag),
        ]

        container = ComponentV2Factory.build_container(
            title=t(self.lang, "gacha.hub_title"),
            emoji="🎰",
            subtitle=t(self.lang, "gacha.hub_subtitle", user=self.user.display_name),
            sections=sections,
            thumbnail_url=user_avatar_url(self.user),
            action_rows=rows,
            accent_color=V2Palette.BRAND,
            footer_text=t(self.lang, "gacha.hub_footer"),
            brand=self.guild.name,
        )
        self.add_item(container)

    async def _on_select_tier(
        self, interaction: discord.Interaction, values: list[str]
    ) -> None:
        chosen = int(values[0]) if values else 1
        self.selected_tier = max(1, min(5, chosen))
        self.last_outcomes = None
        self.config = await self.cog.bot.db.get_gacha_config(self.guild.id)
        self.wallet = await self.cog.bot.db.get(
            UserEconomy, self.guild.id, self.user.id
        )
        self.inventory = await self.cog.bot.db.list_gacha_inventory(
            self.guild.id, self.user.id
        )
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)

    async def _on_pull_x1(self, interaction: discord.Interaction) -> None:
        await self._execute_pull(interaction, 1)

    async def _on_pull_x10(self, interaction: discord.Interaction) -> None:
        await self._execute_pull(interaction, 10)

    async def _execute_pull(
        self, interaction: discord.Interaction, count: int
    ) -> None:
        outcomes, cfg, wallet, inv = await self.cog.roll_gacha_for_user(
            guild=self.guild,
            user=interaction.user,
            tier_num=self.selected_tier,
            pull_count=count,
        )
        self.config = cfg
        self.wallet = wallet
        self.inventory = inv
        self.last_outcomes = outcomes
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)

    async def _on_open_bag(self, interaction: discord.Interaction) -> None:
        from bot.cogs.gacha import build_owner_infinite_gacha_inventory

        is_owner = await is_owner_equivalent(
            self.cog.bot, self.guild, interaction.user
        )
        inv = await self.cog.bot.db.list_gacha_inventory(
            self.guild.id, interaction.user.id
        )
        if is_owner:
            cfg = await self.cog.bot.db.get_gacha_config(self.guild.id)
            inv = build_owner_infinite_gacha_inventory(
                cfg, self.guild.id, interaction.user.id, inv
            )
        wallet = await self.cog.bot.db.get(
            UserEconomy, self.guild.id, interaction.user.id
        )
        bag_view = GachaInventoryView(
            self.cog,
            guild=self.guild,
            user=interaction.user,
            items=inv,
            wallet=wallet,
            is_owner=is_owner,
            lang=self.lang,
        )
        await ComponentV2Factory.edit_v2(interaction, bag_view)


class GachaInventoryView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Gacha,
        *,
        guild: discord.Guild,
        user: discord.abc.User,
        items: list[GachaInventoryItem],
        wallet: UserEconomy,
        selected_item_id: str | None = None,
        is_owner: bool = False,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=user.id, lang=lang, timeout=240.0)
        self.cog = cog
        self.guild = guild
        self.user = user
        self.items = items
        self.wallet = wallet
        self.is_owner = is_owner
        redeemable = [
            it
            for it in items
            if it.item_type in ("owo_card", "vnd_card") and it.quantity > 0
        ]
        if selected_item_id and any(
            it.item_id == selected_item_id for it in redeemable
        ):
            self.selected_item_id: str | None = selected_item_id
        else:
            self.selected_item_id = redeemable[0].item_id if redeemable else None
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id is not None and interaction.user.id != self.author_id:
            await private_notice(
                interaction, t(self.lang, "v2.err.owner_only"), danger=True
            )
            return False
        return True

    def _rebuild(self) -> None:
        self.clear_items()
        sections: list[str] = []
        if not self.items:
            sections.append(t(self.lang, "gacha.inv_empty"))
        else:
            lines: list[str] = ["**🎒 Vật phẩm & Thẻ Gacha đang sở hữu:**"]
            for it in self.items:
                tag = (
                    "🔑 *Đổi Key Web*"
                    if it.item_type in ("owo_card", "vnd_card")
                    else "⚡ *Dùng qua `/use`*"
                )
                qty_str = "∞" if self.is_owner else f"{it.quantity:,}"
                lines.append(
                    f"• **{it.item_name}** (`{it.item_id}`) × **`{qty_str}`** — Bậc {it.source_tier} · {tag}"
                )
            lines.append(
                "\n💡 *Gõ `/use <mã_vật_phẩm>` (hoặc `muse <mã>`) hay bấm nút **`🔑 Tạo Key Đổi Web`** bên dưới để nhận Key riêng tư!*"
            )
            sections.append("\n".join(lines))

        classic_lines: list[str] = []
        if self.is_owner:
            classic_lines.extend(
                [
                    "📦 Hộp thú (`lootbox`) × `∞`",
                    "🧰 Hộp vũ khí (`weapon_crate`) × `∞`",
                    "🧩 Mảnh vũ khí (`weapon_shards`) × `∞`",
                    "✨ Essence (`essence`) × `∞`",
                    "✨ Bình EXP (`xp_booster`) × `∞`",
                    "🎁 Hộp bí ẩn (`mystery_box`) × `∞`",
                    "💍 Toàn bộ Nhẫn / Bùa / Khiên (`shop`) × `∞`",
                ]
            )
        else:
            if self.wallet.lootboxes > 0:
                classic_lines.append(
                    f"📦 Hộp thú (`lootbox`) × `{self.wallet.lootboxes:,}`"
                )
            if self.wallet.weapon_crates > 0:
                classic_lines.append(
                    f"🧰 Hộp vũ khí (`weapon_crate`) × `{self.wallet.weapon_crates:,}`"
                )
            for k, qty in sorted(self.wallet.inventory.items()):
                if qty > 0:
                    classic_lines.append(f"🔹 `{k}` × `{qty:,}`")
        if classic_lines:
            sections.append(
                "**📦 Túi đồ Economy cơ bản:**\n" + " • ".join(classic_lines[:10])
            )

        redeemable = [
            it
            for it in self.items
            if it.item_type in ("owo_card", "vnd_card") and it.quantity > 0
        ]
        rows: list[discord.ui.ActionRow[Any]] = []
        if redeemable:
            options = [
                discord.SelectOption(
                    label=clamp_text(
                        f"{it.item_name} (x{'∞' if self.is_owner else it.quantity})",
                        95,
                    ),
                    value=it.item_id,
                    description=f"Mã: {it.item_id} • Hũ Bậc {it.source_tier}",
                    default=(it.item_id == self.selected_item_id),
                )
                for it in redeemable[:25]
            ]
            sel = _StringSelect(
                placeholder="Chọn Thẻ OwO / VND để tạo Key đổi Web...",
                options=options,
                handler=self._on_select_card,
            )
            rows.append(discord.ui.ActionRow(sel))

        btn_key = _ActionButton(
            style=discord.ButtonStyle.success,
            label="🔑 Tạo Key Đổi Web",
            disabled=(not redeemable or self.selected_item_id is None),
            handler=self._on_generate_key,
        )
        btn_gacha = _ActionButton(
            style=discord.ButtonStyle.primary,
            label="🎰 Mở Sảnh Gacha",
            handler=self._on_back_to_gacha,
        )
        rows.append(discord.ui.ActionRow(btn_key, btn_gacha))

        container = ComponentV2Factory.build_container(
            title=t(self.lang, "gacha.inv_title"),
            emoji="🎒",
            subtitle=t(self.lang, "gacha.inv_subtitle", user=self.user.display_name),
            sections=sections,
            thumbnail_url=user_avatar_url(self.user),
            action_rows=rows,
            accent_color=V2Palette.BRAND,
            footer_text=t(self.lang, "gacha.hub_footer"),
            brand=self.guild.name,
        )
        self.add_item(container)

    async def _on_select_card(
        self, interaction: discord.Interaction, values: list[str]
    ) -> None:
        if values:
            self.selected_item_id = str(values[0])
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)

    async def _on_generate_key(self, interaction: discord.Interaction) -> None:
        if not self.selected_item_id:
            await private_notice(
                interaction, t(self.lang, "gacha.err_no_card"), danger=True
            )
            return
        key = await self.cog.consume_card_and_create_key(
            guild=self.guild,
            user=interaction.user,
            item_id=self.selected_item_id,
        )
        self.items = await self.cog.bot.db.list_gacha_inventory(
            self.guild.id, interaction.user.id
        )
        self.wallet = await self.cog.bot.db.get(
            UserEconomy, self.guild.id, interaction.user.id
        )
        redeemable = [
            it
            for it in self.items
            if it.item_type in ("owo_card", "vnd_card") and it.quantity > 0
        ]
        if not any(it.item_id == self.selected_item_id for it in redeemable):
            self.selected_item_id = redeemable[0].item_id if redeemable else None
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)
        key_view = build_gacha_redeem_key_view(
            key, lang=self.lang, brand=self.guild.name
        )
        await interaction.followup.send(
            view=key_view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _on_back_to_gacha(self, interaction: discord.Interaction) -> None:
        cfg = await self.cog.bot.db.get_gacha_config(self.guild.id)
        wallet = await self.cog.bot.db.get(
            UserEconomy, self.guild.id, interaction.user.id
        )
        inv = await self.cog.bot.db.list_gacha_inventory(
            self.guild.id, interaction.user.id
        )
        hub = GachaHubView(
            self.cog,
            guild=self.guild,
            user=interaction.user,
            config=cfg,
            wallet=wallet,
            inventory=inv,
            selected_tier=1,
            lang=self.lang,
        )
        await ComponentV2Factory.edit_v2(interaction, hub)


class GachaVndStockModal(discord.ui.Modal, title="Cập Nhật Quỹ Thẻ VND 10k"):
    stock_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Số lượng Thẻ VND 10,000đ còn lại (>= 0)",
        placeholder="VD: 5",
        required=True,
        max_length=6,
    )

    def __init__(self, parent_view: GachaConfigView) -> None:
        super().__init__()
        self.parent_view = parent_view
        self.stock_input.default = str(parent_view.config.vnd_stock_remaining)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.stock_input.value or "").strip()
        try:
            next_stock = int(raw)
            if next_stock < 0 or next_stock > 10_000:
                raise ValueError
        except ValueError:
            await private_notice(
                interaction,
                "Số lượng quỹ Thẻ VND phải là số nguyên từ `0` đến `10,000`.",
                danger=True,
            )
            return
        cfg = await self.parent_view.cog.bot.db.get_gacha_config(
            self.parent_view.guild.id
        )
        cfg.vnd_stock_remaining = next_stock
        saved = await self.parent_view.cog.bot.db.upsert_gacha_config(cfg)
        self.parent_view.config = saved
        self.parent_view._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self.parent_view)


class GachaTierEditModal(discord.ui.Modal):
    price_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Giá 1 lượt quay (MoonCoin >= 1,000)",
        required=True,
        max_length=15,
    )
    weights_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Tỉ lệ từng ô (id=weight, mỗi dòng 1 mục)",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=800,
    )

    def __init__(self, parent_view: GachaConfigView, tier_num: int) -> None:
        super().__init__(title=f"Chỉnh Giá & Tỉ Lệ — Bậc {tier_num}")
        self.parent_view = parent_view
        self.tier_num = tier_num
        spec = parent_view.config.get_tier(tier_num)
        self.price_input.default = str(int(spec.get("price", 50_000)))
        lines = [
            f"{e.get('id')}={float(e.get('weight', 0)):g}"
            for e in (spec.get("entries") or [])
        ]
        self.weights_input.default = "\n".join(lines)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_price = (
            str(self.price_input.value or "")
            .replace(",", "")
            .replace("_", "")
            .strip()
        )
        try:
            next_price = int(raw_price)
            if next_price < 1_000 or next_price > 1_000_000_000_000:
                raise ValueError
        except ValueError:
            await private_notice(
                interaction,
                "Giá quay không hợp lệ (phải từ `1,000` MoonCoin trở lên).",
                danger=True,
            )
            return

        parsed_weights: dict[str, float] = {}
        for raw_line in str(self.weights_input.value or "").splitlines():
            line = raw_line.strip()
            if not line or "=" not in line:
                continue
            k, v = line.split("=", 1)
            try:
                w = float(v.strip())
                if w < 0:
                    raise ValueError
            except ValueError:
                await private_notice(
                    interaction,
                    f"Trọng số không hợp lệ tại dòng `{line}`.",
                    danger=True,
                )
                return
            parsed_weights[k.strip()] = w

        cfg = await self.parent_view.cog.bot.db.get_gacha_config(
            self.parent_view.guild.id
        )
        spec = cfg.get_tier(self.tier_num)
        total = 0.0
        for entry in spec.get("entries") or []:
            eid = str(entry.get("id"))
            if eid in parsed_weights:
                entry["weight"] = parsed_weights[eid]
            total += max(0.0, float(entry.get("weight", 0.0) or 0.0))
        if total <= 0:
            await private_notice(
                interaction,
                "Tổng trọng số của hũ phải lớn hơn `0`.",
                danger=True,
            )
            return
        spec["price"] = next_price
        saved = await self.parent_view.cog.bot.db.upsert_gacha_config(cfg)
        self.parent_view.config = saved
        self.parent_view._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self.parent_view)


class GachaConfigView(BaseV2LayoutView):
    def __init__(
        self,
        cog: Gacha,
        *,
        guild: discord.Guild,
        author_id: int,
        config: GachaConfig,
        selected_tier: int = 5,
        notice: str | None = None,
        lang: str = DEFAULT_LANGUAGE,
    ) -> None:
        super().__init__(author_id=author_id, lang=lang, timeout=240.0)
        self.cog = cog
        self.guild = guild
        self.config = config
        self.selected_tier = max(1, min(5, int(selected_tier)))
        self.notice = notice
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await is_owner_equivalent(
            self.cog.bot, self.guild, interaction.user
        ):
            await private_notice(
                interaction,
                "Chỉ **Owner BOT** hoặc **Owner Server** mới có quyền chỉnh `/gachaconfig`.",
                danger=True,
            )
            return False
        if self.author_id is not None and interaction.user.id != self.author_id:
            await private_notice(
                interaction, t(self.lang, "v2.err.owner_only"), danger=True
            )
            return False
        return True

    def _rebuild(self) -> None:
        self.clear_items()
        ch_mention = (
            f"<#{self.config.payout_log_channel_id}>"
            if self.config.payout_log_channel_id
            else "`Chưa đặt (chỉ gửi DM cho 2 Owner)`"
        )
        overview = (
            f"💵 **Quỹ Thẻ VND 10k còn lại (`vnd_stock_remaining`):** **`{self.config.vnd_stock_remaining}`** thẻ\n"
            f"📢 **Kênh báo trúng thưởng Web (`payout_log_channel_id`):** {ch_mention}\n"
            f"🛡️ **Bảo vệ ngân sách:** Khi quỹ VND = `0`, ô `3%` Thẻ VND ở Bậc 5 tự động chuyển sang **Thẻ OwO Random VIP**."
        )
        spec = self.config.get_tier(self.selected_tier)
        t_num = int(spec.get("tier", self.selected_tier))
        t_name = str(spec.get("name", f"Bậc {t_num}"))
        t_price = int(spec.get("price", 0))
        tier_detail = (
            f"### ⚙️ Đang xem: Bậc {t_num} — {t_name} (`{t_price:,} MC / lượt`)\n"
            + format_tier_pool_summary(
                spec, vnd_stock_remaining=self.config.vnd_stock_remaining
            )
        )
        sections = [overview, tier_detail]
        if self.notice:
            sections.append(f"✅ {self.notice}")

        tier_opts = [
            discord.SelectOption(
                label=f"Bậc {int(s['tier'])} — {s['name']}",
                value=str(int(s["tier"])),
                description=f"Giá: {int(s['price']):,} MC",
                emoji=str(s.get("emoji", "🎰")),
                default=(int(s["tier"]) == t_num),
            )
            for s in self.config.tiers
        ]
        tier_sel = _StringSelect(
            placeholder="Chọn Bậc Gacha để xem / chỉnh giá & tỉ lệ...",
            options=tier_opts,
            handler=self._on_select_tier,
        )
        ch_sel = _ChannelPicker(
            placeholder="Chọn kênh Log báo trúng thưởng Gacha Web...",
            handler=self._on_select_channel,
        )
        btn_edit_tier = _ActionButton(
            style=discord.ButtonStyle.primary,
            label=f"💰 Sửa Bậc {t_num}",
            handler=self._on_edit_tier,
        )
        btn_stock = _ActionButton(
            style=discord.ButtonStyle.success,
            label="💵 Đặt Quỹ VND",
            handler=self._on_edit_stock,
        )
        btn_reset = _ActionButton(
            style=discord.ButtonStyle.danger,
            label="🔄 Khôi Phục 5 Bậc Mặc Định",
            handler=self._on_reset_defaults,
        )

        rows: list[discord.ui.ActionRow[Any]] = [
            discord.ui.ActionRow(tier_sel),
            discord.ui.ActionRow(ch_sel),
            discord.ui.ActionRow(btn_edit_tier, btn_stock, btn_reset),
        ]
        container = ComponentV2Factory.build_container(
            title="⚙️ Bảng Điều Khiển Gacha Live-Ops",
            subtitle="Chỉ dành cho Owner BOT & Owner Server",
            sections=sections,
            action_rows=rows,
            accent_color=V2Palette.BRAND,
            footer_text="Moonys Live-Ops • Mọi thay đổi áp dụng tức thì không cần restart",
            brand=self.guild.name,
        )
        self.add_item(container)

    async def _on_select_tier(
        self, interaction: discord.Interaction, values: list[str]
    ) -> None:
        self.selected_tier = max(1, min(5, int(values[0]))) if values else 5
        self.notice = None
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)

    async def _on_select_channel(
        self, interaction: discord.Interaction, cid: int | None
    ) -> None:
        cfg = await self.cog.bot.db.get_gacha_config(self.guild.id)
        cfg.payout_log_channel_id = cid
        self.config = await self.cog.bot.db.upsert_gacha_config(cfg)
        self.notice = (
            f"Đã đặt kênh log trúng thưởng: <#{cid}>"
            if cid
            else "Đã xóa kênh log trúng thưởng."
        )
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)

    async def _on_edit_tier(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            GachaTierEditModal(self, self.selected_tier)
        )

    async def _on_edit_stock(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GachaVndStockModal(self))

    async def _on_reset_defaults(self, interaction: discord.Interaction) -> None:
        from bot.database.models import default_gacha_tiers

        cfg = await self.cog.bot.db.get_gacha_config(self.guild.id)
        cfg.tiers = default_gacha_tiers()
        self.config = await self.cog.bot.db.upsert_gacha_config(cfg)
        self.notice = "Đã khôi phục giá & tỉ lệ mặc định cho cả 5 Bậc Gacha."
        self._rebuild()
        await ComponentV2Factory.edit_v2(interaction, self)
