from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, Self, cast

import discord

from bot.database.models import (
    TET_EVENT_KEYS,
    TetEventKey,
    TetScheduledEvent,
    TetSpecialEventState,
)
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    clamp_text,
)

if TYPE_CHECKING:
    from bot.cogs.tet_events import AuctionSession, TetEvents
    from bot.main import Moonys

AuctionPresetKey = Literal["clear_debt", "staff_cosplay", "custom_role", "blind_box"]

AUCTION_PRESET_LABELS: dict[AuctionPresetKey, str] = {
    "clear_debt": "🧹 Thẻ Xóa Nợ Toàn Tập",
    "staff_cosplay": "🎭 Đổi Biệt Danh + Role (Bot) & Avatar Staff 24h (Staff tự đổi)",
    "custom_role": "👑 Role Tự Chọn Tên + Màu + Icon (30 Ngày)",
    "blind_box": "🎁 Túi Mù Thần Tài (Blind Box)",
}


def build_tet_event_card(
    title: str,
    body: str,
    *,
    accent: int = V2Palette.TET_RED,
    footer: str | None = "Moonys Tết Đinh Mùi 2027",
) -> BaseV2LayoutView:
    return ComponentV2Factory.build_card(
        title=title,
        sections=[clamp_text(body, 3400)],
        accent_color=accent,
        footer_text=footer,
    )


class _CallbackButton(discord.ui.Button[Any]):
    def __init__(
        self,
        *,
        on_click: Callable[[discord.Interaction], Awaitable[None]],
        label: str,
        style: discord.ButtonStyle,
        custom_id: str | None = None,
        disabled: bool = False,
    ) -> None:
        super().__init__(
            label=label,
            style=style,
            custom_id=custom_id,
            disabled=disabled,
        )
        self._on_click = on_click

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._on_click(interaction)


class DutchAuctionView(BaseV2LayoutView):
    def __init__(
        self,
        cog: TetEvents,
        session: AuctionSession,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.session = session
        self._render()

    def _render(self) -> None:
        self.clear_items()
        s = self.session
        progress = max(
            0.0,
            min(
                1.0,
                (s.current_price - s.min_price) / max(1, s.start_price - s.min_price),
            ),
        )
        filled = round(progress * 10)
        bar = "🟥" * filled + "🟨" * (10 - filled)

        if s.winner_id is not None:
            status_line = f"🏆 **ĐÃ CHỐT ĐƠN!** Người thắng: <@{s.winner_id}> • Giá chốt: **{s.final_price:,} MoonCoin**"
            accent = int(V2Palette.SUCCESS)
        elif s.ended:
            status_line = "⌛ **Phiên đấu giá đã kết thúc (chưa có người chốt).**"
            accent = int(V2Palette.SLATE)
        else:
            status_line = (
                f"💰 Giá hiện tại: **`{s.current_price:,} MoonCoin`**\n"
                f"📉 Giảm **`{s.step_amount:,}`** mỗi `{s.interval_seconds}s` • Giá sàn: `{s.min_price:,}`\n"
                f"{bar}"
            )
            accent = int(V2Palette.TET_GOLD)

        lines = [
            f"🎁 **Vật phẩm:** {s.item_title}",
            status_line,
            "⚠️ *Lưu ý: Tài khoản Chế độ Vô Cực (`inf`) & tài khoản đang bị Ban Bot không được tham gia.*",
        ]
        if s.extra_note:
            lines.append(s.extra_note)

        container: discord.ui.Container[Any] = discord.ui.Container(accent_color=accent)
        container.add_item(discord.ui.TextDisplay(content="## 🎭 PHIÊN CHỢ TẾT — ĐẤU GIÁ NGƯỢC"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(content="\n".join(lines)))

        if not s.ended and s.winner_id is None:
            btn = _CallbackButton(
                on_click=self._on_claim,
                label="🔨 CHỐT GIÁ NGAY!",
                style=discord.ButtonStyle.danger,
                custom_id=f"tet_auction_claim:{s.auction_id}",
            )
            row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
            row.add_item(btn)
            container.add_item(row)

        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(content="-# Moonys Tết Đinh Mùi 2027 • Đấu Giá Ngược"))
        self.add_item(container)

    def refresh(self) -> None:
        self._render()

    async def _on_claim(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_auction_claim(interaction, self)


class BlindBoxControlView(BaseV2LayoutView):
    def __init__(
        self,
        cog: TetEvents,
        *,
        guild_id: int,
        box_id: str,
        winner_id: int,
        paid_price: int,
        host_id: int,
    ) -> None:
        super().__init__(timeout=1800)
        self.cog = cog
        self.guild_id = guild_id
        self.box_id = box_id
        self.winner_id = winner_id
        self.paid_price = paid_price
        self.host_id = host_id
        self.opened_summary: str | None = None
        self.countdown_text: str | None = None
        self._render()

    def _render(self) -> None:
        self.clear_items()
        container: discord.ui.Container[Any] = discord.ui.Container(
            accent_color=int(V2Palette.SUCCESS if self.opened_summary else V2Palette.TET_RED)
        )
        container.add_item(discord.ui.TextDisplay(content="## 🎁 TÚI MÙ THẦN TÀI — UNBOXING LIVE"))
        container.add_item(discord.ui.Separator())

        if self.opened_summary:
            body = (
                f"👤 Chủ nhân túi mù: <@{self.winner_id}>\n"
                f"💸 Giá đã chốt: **{self.paid_price:,} MoonCoin**\n\n"
                f"{self.opened_summary}"
            )
        elif self.countdown_text:
            body = (
                f"👤 Chủ nhân túi mù: <@{self.winner_id}>\n"
                f"💸 Giá đã chốt: **{self.paid_price:,} MoonCoin**\n\n"
                f"### {self.countdown_text}"
            )
        else:
            body = (
                f"👤 Chủ nhân túi mù: <@{self.winner_id}>\n"
                f"💸 Giá đã chốt: **{self.paid_price:,} MoonCoin**\n"
                "🔒 **Trạng thái:** Đang niêm phong (`???`)\n"
                f"🎙️ Host (<@{self.host_id}> hoặc Owner/Admin) bấm nút bên dưới để khui túi mù trực tiếp!"
            )

        container.add_item(discord.ui.TextDisplay(content=body))

        if not self.opened_summary and not self.countdown_text:
            open_btn = _CallbackButton(
                on_click=self._on_open,
                label="🎁 Mở Túi Mù Live (3-2-1)",
                style=discord.ButtonStyle.primary,
                custom_id=f"tet_blindbox_open:{self.box_id}",
            )
            row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
            row.add_item(open_btn)
            container.add_item(row)

        self.add_item(container)

    async def _on_open(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_blind_box_open(interaction, self)


class ArgConfigModal(discord.ui.Modal, title="Cấu Hình Điệp Vụ Giải Cứu Giao Thừa"):
    secret_code: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Giftcode Cuối Cùng (khi ghép đủ manh mối)",
        placeholder="VD: GIAOCUUGIAOTHUA2027",
        max_length=40,
        required=True,
    )
    npc_keyword: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Từ khóa kích hoạt Moonys AI (/ask)",
        placeholder="VD: thien co",
        max_length=60,
        required=True,
    )
    npc_reply_clue: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Mảnh mật mã /ask trả về (viết câu gợi ý)",
        placeholder="VD: Chữ đầu tiên là GIAOCUU...",
        style=discord.TextStyle.paragraph,
        max_length=300,
        required=True,
    )
    web_clue: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Mảnh mật mã hiện trên Web siloneedsleep.xyz/moonys/tet",
        placeholder="VD: Phần giữa là GIAOTHUA...",
        style=discord.TextStyle.paragraph,
        max_length=300,
        required=True,
    )
    hints_raw: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="3 Gợi ý theo mốc (cách nhau bằng dấu |)",
        placeholder="Gợi ý 1 | Gợi ý 2 | Gợi ý 3",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, cog: TetEvents, parent_view: ArgCommandCenterView, state: TetSpecialEventState) -> None:
        super().__init__()
        self.cog = cog
        self.parent_view = parent_view
        if state.arg_code:
            self.secret_code.default = state.arg_code
        if state.arg_npc_keyword:
            self.npc_keyword.default = state.arg_npc_keyword
        if state.arg_npc_reply_clue:
            self.npc_reply_clue.default = state.arg_npc_reply_clue
        if state.arg_web_clue:
            self.web_clue.default = state.arg_web_clue
        if state.arg_hints:
            self.hints_raw.default = " | ".join(state.arg_hints[:3])

    async def on_submit(self, interaction: discord.Interaction) -> None:
        hints = [h.strip() for h in str(self.hints_raw.value).split("|") if h.strip()][:3]
        await self.cog.handle_arg_config_submit(
            interaction,
            self.parent_view,
            secret_code=str(self.secret_code.value).strip().upper(),
            npc_keyword=str(self.npc_keyword.value).strip(),
            npc_reply_clue=str(self.npc_reply_clue.value).strip(),
            web_clue=str(self.web_clue.value).strip(),
            hints=hints,
        )


class ArgCommandCenterView(BaseV2LayoutView):
    def __init__(self, cog: TetEvents, state: TetSpecialEventState, actor_id: int) -> None:
        super().__init__(timeout=900)
        self.cog = cog
        self.state = state
        self.actor_id = actor_id
        self._render()

    def refresh(self, state: TetSpecialEventState) -> None:
        self.state = state
        self._render()

    def _render(self) -> None:
        self.clear_items()
        s = self.state
        status = "🔴 **ĐANG KÍCH HOẠT (Sự Cố Hacker)**" if s.arg_active else "⚪ **Đang Chờ Kích Hoạt**"
        body = (
            f"Trạng thái: {status}\n"
            f"🔐 Giftcode ARG: `{s.arg_code or 'Chưa đặt'}` (Top 10 `/redeem`)\n"
            f"🤖 Từ khóa `/ask` NPC: `{s.arg_npc_keyword or 'Chưa đặt'}`\n"
            f"🌐 Mảnh Web (`siloneedsleep.xyz/moonys/tet`): `{clamp_text(s.arg_web_clue or 'Chưa đặt', 120)}`\n"
            f"💡 Gợi ý đã thả: **{s.arg_hints_sent}/{len(s.arg_hints)}**\n"
            f"🏆 Đã giải cứu: **{len(s.arg_winners)}/10**"
        )
        container: discord.ui.Container[Any] = discord.ui.Container(
            accent_color=int(V2Palette.DANGER if s.arg_active else V2Palette.TET_GOLD)
        )
        container.add_item(discord.ui.TextDisplay(content="## 🕵️ TRUNG TÂM ĐIỆP VỤ GIẢI CỨU GIAO THỪA (ARG)"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(content=body))

        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
        row.add_item(
            _CallbackButton(
                on_click=self._on_config,
                label="⚙️ Cấu Hình Mật Mã ARG",
                style=discord.ButtonStyle.secondary,
            )
        )
        row.add_item(
            _CallbackButton(
                on_click=self._on_toggle,
                label="🛑 Kết Thúc ARG" if s.arg_active else "🚨 Kích Hoạt Sự Cố Hacker",
                style=discord.ButtonStyle.danger if not s.arg_active else discord.ButtonStyle.secondary,
            )
        )
        row.add_item(
            _CallbackButton(
                on_click=self._on_hint,
                label="💡 Thả Gợi Ý Tiếp Theo",
                style=discord.ButtonStyle.primary,
                disabled=not s.arg_active or s.arg_hints_sent >= len(s.arg_hints),
            )
        )

        container.add_item(row)
        self.add_item(container)

    async def _on_config(self, interaction: discord.Interaction) -> None:
        if not await self.cog.can_host_tet_event(interaction):
            return
        await interaction.response.send_modal(ArgConfigModal(self.cog, self, self.state))

    async def _on_toggle(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_arg_toggle(interaction, self)

    async def _on_hint(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_arg_next_hint(interaction, self)


class XongDatRaceView(BaseV2LayoutView):
    def __init__(self, cog: TetEvents, state: TetSpecialEventState) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.state = state
        self._render()

    def refresh(self, state: TetSpecialEventState) -> None:
        self.state = state
        self._render()

    def _render(self) -> None:
        self.clear_items()
        s = self.state
        ends_ts = int(s.xongdat_ends_at or 0)
        winners_text = (
            "\n".join(f"{idx + 1}. <@{uid}>" for idx, uid in enumerate(s.xongdat_winners[:3]))
            if s.xongdat_winners
            else "*Chưa có Thần Tài nào về đích — cơ hội vẫn đang mở!*"
        )
        body = (
            f"⏳ Kết thúc lúc: <t:{ends_ts}:T> (<t:{ends_ts}:R>)\n\n"
            "**📋 3 Nhiệm Vụ Solo Xông Đất:**\n"
            "1. 💬 Gửi ít nhất **1 lời chúc Tết** trong kênh chat từ khi mở cổng\n"
            "2. ☀️ Đã nhận lộc **`/daily`** hôm nay\n"
            "3. 🎮 Trên Mini App (`siloneedsleep.xyz/moonys/games`): đạt **`2048 ≥ 512`** hoặc thắng **1 ván Nối 4 với Bot AI (Thường/Khó)**\n\n"
            f"**👑 Top 3 Thần Tài 2027 ({len(s.xongdat_winners)}/3):**\n{winners_text}\n\n"
            "🎁 *Phần thưởng: Role Thần Tài 2027 • `x2` Thưởng Nhiệm Vụ Tết • 1 Lượt Phát Lì Xì 500K Miễn Phí!*"
        )
        container: discord.ui.Container[Any] = discord.ui.Container(accent_color=int(V2Palette.TET_GOLD))
        container.add_item(discord.ui.TextDisplay(content="## ✨ AI LÀ THẦN TÀI XÔNG ĐẤT? (10 PHÚT VÀNG)"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(content=body))

        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
        row.add_item(
            _CallbackButton(
                on_click=self._on_check,
                label="⚡ Kiểm Tra & Xông Đất Ngay",
                style=discord.ButtonStyle.success,
                disabled=not s.xongdat_active,
                custom_id=f"tet_xongdat_check:{s.guild_id}",
            )
        )
        row.add_item(
            _CallbackButton(
                on_click=self._on_free_lixi,
                label="🧧 Phát Lộc Đầu Năm — Miễn Phí",
                style=discord.ButtonStyle.danger,
                disabled=not s.xongdat_active,
                custom_id=f"tet_xongdat_lixi:{s.guild_id}",
            )
        )

        container.add_item(row)
        self.add_item(container)

    async def _on_check(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_xongdat_check(interaction, self)

    async def _on_free_lixi(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_xongdat_free_lixi(interaction, self)


class UnoTeamModal(discord.ui.Modal, title="Đăng Ký Giải Đấu UNO 2v2 Cặp Đôi"):
    team_name: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Tên Đội Thi Đấu",
        placeholder="VD: Cặp Đôi Ánh Trăng",
        max_length=40,
        required=True,
    )
    partner_id: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Discord ID Đồng Đội (bỏ trống nếu ghép với Vợ/Chồng)",
        placeholder="VD: 914831312295165982",
        max_length=25,
        required=False,
    )

    def __init__(self, cog: TetEvents, parent_view: SeDuyenUnoBoardView) -> None:
        super().__init__()
        self.cog = cog
        self.parent_view = parent_view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_uno_team_register(
            interaction,
            self.parent_view,
            team_name=str(self.team_name.value).strip(),
            partner_id_raw=str(self.partner_id.value).strip(),
        )


class SeDuyenUnoBoardView(BaseV2LayoutView):
    def __init__(self, cog: TetEvents, state: TetSpecialEventState) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.state = state
        self._render()

    def refresh(self, state: TetSpecialEventState) -> None:
        self.state = state
        self._render()

    def _render(self) -> None:
        self.clear_items()
        s = self.state
        ring_status = (
            "💍 **Tài trợ Nhẫn Cưới Miễn Phí:** `ĐANG BẬT` (Người độc thân chưa có nhẫn được tặng nhẫn khi `/marry`!)"
            if s.seduyen_free_ring_active
            else "💍 **Tài trợ Nhẫn Cưới Miễn Phí:** `Đang Tắt`"
        )
        teams = s.uno_2v2_teams
        if teams:
            team_lines = "\n".join(
                f"{idx + 1}. **{t.get('team_name', 'Đội')}** — <@{t.get('captain_id')}> & <@{t.get('partner_id')}>"
                for idx, t in enumerate(teams[:15])
            )
        else:
            team_lines = "*Chưa có cặp đôi nào đăng ký — hãy là cặp đầu tiên!*"

        body = (
            f"{ring_status}\n\n"
            "🎙️ **Luật Vui Voice:** *Đã nhìn thấy bài đồng đội trên màn hình nên **CẤM** đọc thẳng tên lá bài trên mic — chỉ được ra ám hiệu bóng gió!*\n\n"
            f"**💘 Danh Sách Đội Đăng Ký ({len(teams)} đội):**\n{team_lines}"
        )

        container: discord.ui.Container[Any] = discord.ui.Container(accent_color=int(V2Palette.LOVE))
        container.add_item(discord.ui.TextDisplay(content="## 💘 SE DUYÊN ĐẦU XUÂN & GIẢI ĐẤU UNO 2v2"))
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(content=clamp_text(body, 3200)))

        row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
        row.add_item(
            _CallbackButton(
                on_click=self._on_register,
                label="💘 Đăng Ký Cặp Đôi UNO 2v2",
                style=discord.ButtonStyle.success,
                custom_id=f"tet_uno_reg:{s.guild_id}",
            )
        )
        row.add_item(
            discord.ui.Button(
                label="🃏 Mở Sảnh UNO 2v2 Trên Mini App",
                style=discord.ButtonStyle.link,
                url="https://siloneedsleep.xyz/moonys/games/uno",
            )
        )
        row.add_item(
            _CallbackButton(
                on_click=self._on_toggle_ring,
                label="💍 Bật/Tắt Tài Trợ Nhẫn Cưới",
                style=discord.ButtonStyle.secondary,
                custom_id=f"tet_seduyen_ring:{s.guild_id}",
            )
        )

        container.add_item(row)
        self.add_item(container)

    async def _on_register(self, interaction: discord.Interaction) -> None:
        await self.cog.open_uno_team_modal(interaction, self)

    async def _on_toggle_ring(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_seduyen_ring_toggle(interaction, self)


async def run_blind_box_countdown(
    message: discord.Message,
    view: BlindBoxControlView,
) -> None:
    for step in ("⏳ Đang khui niêm phong... **3**", "⏳ Đang khui niêm phong... **2**", "⏳ Đang khui niêm phong... **1**"):
        view.countdown_text = step
        view._render()
        await message.edit(view=view)
        await asyncio.sleep(1.0)
    view.countdown_text = None


TET_EVENT_BUTTON_META: dict[TetEventKey, tuple[str, str]] = {
    "daugia": ("🎭", "Đấu Giá"),
    "arg": ("🕵️", "ARG"),
    "xongdat": ("✨", "Xông Đất"),
    "seduyen": ("💘", "Se Duyên"),
}


class TetScheduleEditModal(discord.ui.Modal, title="Đổi Giờ Lịch Sự Kiện Tết 2027"):
    event_key_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Mã sự kiện (daugia / arg / xongdat / seduyen)",
        placeholder="VD: daugia",
        max_length=16,
        required=True,
    )
    time_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Thời gian mới (DD/MM/YYYY HH:MM hoặc +6m)",
        placeholder="VD: 04/02/2027 20:30 hoặc +6m để test nhắc 5 phút",
        max_length=32,
        required=True,
    )
    channel_input: discord.ui.TextInput[Any] = discord.ui.TextInput(
        label="Channel ID thông báo (bỏ trống = giữ nguyên)",
        placeholder="VD: 1516046884609720350",
        max_length=25,
        required=False,
    )

    def __init__(self, cog: TetEvents, guild_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_schedule_edit_modal(
            interaction,
            guild_id=self.guild_id,
            raw_key=str(self.event_key_input.value).strip().lower(),
            raw_time=str(self.time_input.value).strip(),
            raw_channel=str(self.channel_input.value).strip(),
        )


class TetReminderAllButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^tetrem:all:(?P<guild_id>\d+)$",
):
    def __init__(self, guild_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Nhắc Tất Cả Qua DM",
                emoji="🔔",
                style=discord.ButtonStyle.danger,
                custom_id=f"tetrem:all:{int(guild_id)}",
            )
        )
        self.guild_id = int(guild_id)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        cog = cast("TetEvents | None", bot.get_cog("TetEvents"))
        if cog is None:
            await interaction.response.send_message(
                view=build_tet_event_card(
                    "⚠️ Tạm Thời Chưa Sẵn Sàng",
                    "Phân hệ Sự Kiện Tết đang khởi động lại, vui lòng thử lại sau giây lát.",
                    accent=int(V2Palette.WARNING),
                ),
                ephemeral=True,
            )
            return
        await cog.handle_reminder_toggle_all(interaction, self.guild_id)


class TetReminderOneButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^tetrem:one:(?P<guild_id>\d+):(?P<event_key>daugia|arg|xongdat|seduyen)$",
):
    def __init__(self, guild_id: int, event_key: TetEventKey) -> None:
        emoji, short_label = TET_EVENT_BUTTON_META[event_key]
        super().__init__(
            discord.ui.Button(
                label=short_label,
                emoji=emoji,
                style=discord.ButtonStyle.secondary,
                custom_id=f"tetrem:one:{int(guild_id)}:{event_key}",
            )
        )
        self.guild_id = int(guild_id)
        self.event_key: TetEventKey = event_key

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        raw_k = match["event_key"]
        key: TetEventKey = (
            "arg"
            if raw_k == "arg"
            else "xongdat"
            if raw_k == "xongdat"
            else "seduyen"
            if raw_k == "seduyen"
            else "daugia"
        )
        return cls(int(match["guild_id"]), key)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        cog = cast("TetEvents | None", bot.get_cog("TetEvents"))
        if cog is None:
            await interaction.response.send_message(
                view=build_tet_event_card(
                    "⚠️ Tạm Thời Chưa Sẵn Sàng",
                    "Phân hệ Sự Kiện Tết đang khởi động lại, vui lòng thử lại sau giây lát.",
                    accent=int(V2Palette.WARNING),
                ),
                ephemeral=True,
            )
            return
        await cog.handle_reminder_toggle_one(interaction, self.guild_id, self.event_key)


class TetScheduleEditButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"^tetrem:edit:(?P<guild_id>\d+)$",
):
    def __init__(self, guild_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Đổi Giờ Sự Kiện",
                emoji="🕒",
                style=discord.ButtonStyle.secondary,
                custom_id=f"tetrem:edit:{int(guild_id)}",
            )
        )
        self.guild_id = int(guild_id)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("Moonys", interaction.client)
        cog = cast("TetEvents | None", bot.get_cog("TetEvents"))
        if cog is None:
            return
        if not await cog.can_host_tet_event(interaction):
            return
        await interaction.response.send_modal(TetScheduleEditModal(cog, self.guild_id))


def _format_schedule_status(ev: TetScheduledEvent, now: float) -> str:
    start_ts = int(ev.start_at)
    if not ev.enabled:
        return "⚪ Đang tạm tắt"
    if now >= ev.end_at:
        return "✅ Đã kết thúc"
    if now >= ev.start_at:
        return f"🔴 **Đang diễn ra** (đến <t:{int(ev.end_at)}:t>)"
    if ev.start_at - now <= 300:
        return f"🔔 **Sắp bắt đầu!** (<t:{start_ts}:R>)"
    return f"⏳ Sắp diễn ra <t:{start_ts}:R>"


def build_tet_schedule_countdown_view(
    guild_id: int,
    schedules: list[TetScheduledEvent],
    counts: dict[TetEventKey, int],
    *,
    now: float,
) -> BaseV2LayoutView:
    view = BaseV2LayoutView(timeout=None)
    upcoming = [ev for ev in schedules if ev.enabled and ev.end_at > now]
    upcoming.sort(key=lambda item: item.start_at)

    if upcoming:
        nxt = upcoming[0]
        nxt_ts = int(nxt.start_at)
        hero = (
            f"🔥 **SỰ KIỆN TIẾP THEO:** **{nxt.title}**\n"
            f"🕒 Khai màn: <t:{nxt_ts}:F> • **<t:{nxt_ts}:R>**"
        )
    else:
        hero = "🎆 **Chuỗi 4 Đại Sự Kiện Tết Đinh Mùi 2027 đã khép lại trọn vẹn!**"

    by_key = {ev.event_key: ev for ev in schedules}
    blocks: list[str] = [hero, ""]
    for idx, key in enumerate(TET_EVENT_KEYS, start=1):
        ev = by_key.get(key)
        if ev is None:
            continue
        start_ts = int(ev.start_at)
        sub_count = int(counts.get(key, 0))
        blocks.append(
            f"**{idx}. {ev.title}**\n"
            f"📅 <t:{start_ts}:F> • {_format_schedule_status(ev, now)}\n"
            f"🔔 `{sub_count}` người đăng ký nhận nhắc DM trước 5 phút"
        )

    blocks.append(
        "\n💡 *Bấm nút bên dưới để Moonys tự động nhắn DM nhắc bạn đúng **5 phút** trước giờ G (đồng bộ 2 chiều với `siloneedsleep.xyz/moonys/tet`)!*"
    )

    container: discord.ui.Container[Any] = discord.ui.Container(
        accent_color=int(V2Palette.TET_RED)
    )
    container.add_item(
        discord.ui.TextDisplay(
            content="## 🧧 LỊCH TRÌNH & ĐẾM NGƯỢC ĐẠI SỰ KIỆN TẾT ĐINH MÙI 2027"
        )
    )
    container.add_item(discord.ui.Separator())
    container.add_item(discord.ui.TextDisplay(content=clamp_text("\n\n".join(blocks), 3300)))

    row_individual: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
    for key in TET_EVENT_KEYS:
        row_individual.add_item(TetReminderOneButton(guild_id, key))
    container.add_item(row_individual)

    row_controls: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
    row_controls.add_item(TetReminderAllButton(guild_id))
    row_controls.add_item(
        discord.ui.Button(
            label="Xem Đếm Ngược Web",
            emoji="🌐",
            style=discord.ButtonStyle.link,
            url="https://siloneedsleep.xyz/moonys/tet",
        )
    )
    row_controls.add_item(TetScheduleEditButton(guild_id))
    container.add_item(row_controls)

    view.add_item(container)
    return view


def build_tet_dm_reminder_view(event: TetScheduledEvent) -> BaseV2LayoutView:
    view = BaseV2LayoutView(timeout=None)
    start_ts = int(event.start_at)
    jump_line = (
        f"📍 Kênh tổ chức: https://discord.com/channels/{event.guild_id}/{event.channel_id}\n"
        if event.channel_id
        else ""
    )
    body = (
        f"⏰ **Giờ bắt đầu:** <t:{start_ts}:t> (<t:{start_ts}:R>)\n"
        f"📝 **Nội dung:** {event.description}\n"
        f"{jump_line}"
        "🌐 **Trang sự kiện trực tiếp:** https://siloneedsleep.xyz/moonys/tet\n\n"
        "✨ *Hãy vào sẵn Discord / Kênh Voice để không bỏ lỡ phần thưởng mở màn nhé!*"
    )
    container: discord.ui.Container[Any] = discord.ui.Container(
        accent_color=int(V2Palette.TET_GOLD)
    )
    container.add_item(
        discord.ui.TextDisplay(
            content=f"## 🔔 SẮP BẮT ĐẦU TRONG 5 PHÚT: {event.title}"
        )
    )
    container.add_item(discord.ui.Separator())
    container.add_item(discord.ui.TextDisplay(content=clamp_text(body, 3200)))

    row: discord.ui.ActionRow[Any] = discord.ui.ActionRow()
    row.add_item(
        discord.ui.Button(
            label="Mở Moonys Tết Hub",
            emoji="🧧",
            style=discord.ButtonStyle.link,
            url="https://siloneedsleep.xyz/moonys/tet",
        )
    )
    if event.channel_id:
        row.add_item(
            discord.ui.Button(
                label="Vào Kênh Sự Kiện",
                emoji="🚀",
                style=discord.ButtonStyle.link,
                url=f"https://discord.com/channels/{event.guild_id}/{event.channel_id}",
            )
        )
    container.add_item(row)
    view.add_item(container)
    return view
