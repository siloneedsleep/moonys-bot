from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Self, cast

import discord

from bot.database.models import VotePollRecord
from bot.services.vote import BADGES, count_votes, parse_vote_options, winning_options
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
)
from bot.utils.checks import is_owner_equivalent

if TYPE_CHECKING:
    from bot.cogs.vote import Vote
    from bot.main import Moonys


async def notice(interaction: discord.Interaction, text: str, *, danger: bool = False) -> None:
    view = ComponentV2Factory.build_card(title="🗳️ Bình chọn", sections=[text], accent_color=V2Palette.DANGER if danger else V2Palette.BRAND)
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class VoteOptionButton(discord.ui.DynamicItem[discord.ui.Button[Any]], template=r"moonys:vote:opt:(?P<poll_id>[a-zA-Z0-9_-]+):(?P<idx>\d+)"):
    def __init__(self, poll_id: str, idx: int, *, disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(label=BADGES[idx] if 0 <= idx < len(BADGES) else str(idx + 1),
            style=discord.ButtonStyle.secondary, custom_id=f"moonys:vote:opt:{poll_id}:{idx}", disabled=disabled))
        self.poll_id, self.idx = poll_id, idx

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(match["poll_id"], int(match["idx"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Vote | None", cast("Moonys", interaction.client).get_cog("Vote"))
        if cog is None:
            await notice(interaction, "Hệ thống bình chọn hiện không khả dụng.", danger=True)
            return
        await cog.cast_vote(interaction, self.poll_id, self.idx)


class VoteVotersButton(discord.ui.DynamicItem[discord.ui.Button[Any]], template=r"moonys:vote:voters:(?P<poll_id>[a-zA-Z0-9_-]+)"):
    def __init__(self, poll_id: str) -> None:
        super().__init__(discord.ui.Button(label="👥 Xem danh sách phiếu", style=discord.ButtonStyle.secondary, custom_id=f"moonys:vote:voters:{poll_id}"))
        self.poll_id = poll_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(match["poll_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Vote | None", cast("Moonys", interaction.client).get_cog("Vote"))
        if cog is None:
            await notice(interaction, "Hệ thống bình chọn hiện không khả dụng.", danger=True)
            return
        await cog.show_voters(interaction, self.poll_id)


class VoteEndButton(discord.ui.DynamicItem[discord.ui.Button[Any]], template=r"moonys:vote:end:(?P<poll_id>[a-zA-Z0-9_-]+)"):
    def __init__(self, poll_id: str, *, disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(label="🔒 Kết thúc", style=discord.ButtonStyle.danger, custom_id=f"moonys:vote:end:{poll_id}", disabled=disabled))
        self.poll_id = poll_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(match["poll_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Vote | None", cast("Moonys", interaction.client).get_cog("Vote"))
        if cog is None:
            await notice(interaction, "Hệ thống bình chọn hiện không khả dụng.", danger=True)
            return
        await cog.end_from_button(interaction, self.poll_id)


def poll_card(poll: VotePollRecord, guild: discord.Guild | None, *, ping_role_id: int | None = None) -> BaseV2LayoutView:
    counts = count_votes(poll)
    total = len(poll.votes)
    winners = winning_options(poll) if poll.closed else set()
    lines: list[str] = []
    for idx, option in enumerate(poll.options):
        count = counts[idx]
        fraction = count / total if total else 0.0
        filled = max(0, min(12, round(fraction * 12)))
        bar = "▰" * filled + "▱" * (12 - filled)
        crown = " 🏆" if idx in winners else ""
        lines.append(f"{option.get('emoji', BADGES[idx])} **{discord.utils.escape_mentions(option.get('label', ''))}**{crown}\n{bar}  `{fraction * 100:.1f}%` · {count} phiếu")
    mode = "Nhiều lựa chọn" if poll.multiple else "1 lựa chọn"
    privacy = "Ẩn danh" if poll.anonymous else "Công khai"
    ending = f"<t:{int(poll.end_at)}:R>" if poll.end_at else "Không giới hạn thời gian"
    metadata = f"👥 {total} người bình chọn · {mode} · {privacy}\nMã: `{poll.poll_id}` · Kết thúc: {ending}"
    rows: list[discord.ui.ActionRow[Any]] = []
    for start in range(0, len(poll.options), 5):
        buttons = [VoteOptionButton(poll.poll_id, idx, disabled=poll.closed) for idx in range(start, min(start + 5, len(poll.options)))]
        rows.append(discord.ui.ActionRow(*buttons))
    rows.append(discord.ui.ActionRow(VoteVotersButton(poll.poll_id), VoteEndButton(poll.poll_id, disabled=poll.closed)))
    return ComponentV2Factory.build_card(
        title=f"🗳️ {discord.utils.escape_mentions(poll.question)}",
        subtitle=discord.utils.escape_mentions(poll.description) if poll.description else None,
        sections=["\n\n".join(lines), metadata],
        thumbnail_url=guild_icon_url(guild) if guild else None,
        banner_url=poll.banner_url,
        action_rows=rows,
        accent_color=V2Palette.SUCCESS if poll.closed else V2Palette.BRAND,
        footer_text="Đã kết thúc" if poll.closed else "Nhấn lựa chọn để bỏ hoặc thay đổi phiếu",
        outside_text=f"<@&{ping_role_id}>" if ping_role_id else None,
        timeout=None,
    )


class OpenVoteButton(discord.ui.Button[Any]):
    def __init__(self, modal: VoteCreateModal, owner_id: int) -> None:
        super().__init__(label="✍️ Nhập nội dung bình chọn", style=discord.ButtonStyle.primary)
        self.modal, self.owner_id = modal, owner_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id or not await is_owner_equivalent(self.modal.cog.bot, interaction.guild, interaction.user):
            await notice(interaction, "Chỉ chủ server hoặc Owner BOT đã mở bảng mới được thao tác.", danger=True)
            return
        await interaction.response.send_modal(self.modal)


class VoteCreateModal(discord.ui.Modal, title="Tạo bình chọn"):
    def __init__(self, cog: Vote, owner_id: int, channel_id: int, role_id: int | None, duration: int | None, multiple: bool, anonymous: bool, banner: str | None) -> None:
        super().__init__(timeout=600)
        self.cog, self.owner_id, self.channel_id, self.role_id = cog, owner_id, channel_id, role_id
        self.duration, self.multiple, self.anonymous, self.banner = duration, multiple, anonymous, banner
        self.question: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Tiêu đề / câu hỏi", max_length=200)
        self.description: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Mô tả chi tiết", required=False, style=discord.TextStyle.paragraph, max_length=600)
        self.options: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Lựa chọn (mỗi dòng một mục)", style=discord.TextStyle.paragraph, max_length=1500)
        for item in (self.question, self.description, self.options):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or interaction.user.id != self.owner_id or not await is_owner_equivalent(self.cog.bot, interaction.guild, interaction.user):
            await notice(interaction, "Chỉ chủ server hoặc Owner BOT mới được tạo bình chọn.", danger=True)
            return
        try:
            question = str(self.question).strip()
            if not question:
                raise ValueError("Hãy nhập câu hỏi.")
            options = parse_vote_options(str(self.options))
        except ValueError as exc:
            await notice(interaction, str(exc), danger=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            poll, message = await self.cog.create_poll(
                interaction.guild, self.owner_id, self.channel_id, self.role_id,
                self.duration, self.multiple, self.anonymous, self.banner,
                question, str(self.description).strip(), options,
            )
        except (ValueError, TypeError, discord.HTTPException, discord.RateLimited, OSError, TimeoutError):
            await notice(interaction, "Không thể tạo bình chọn. Hãy kiểm tra kênh và quyền bot.", danger=True)
            return
        await notice(interaction, f"Đã tạo bình chọn `{poll.poll_id}`: [Mở bình chọn]({message.jump_url})")

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any] | None = None) -> None:
        await notice(interaction, "Không thể tạo bình chọn. Hãy thử lại sau.", danger=True)


class VoterPageButton(discord.ui.Button["VoterListView"]):
    def __init__(self, delta: int, disabled: bool) -> None:
        super().__init__(label="← Trước" if delta < 0 else "Tiếp →", style=discord.ButtonStyle.secondary, disabled=disabled)
        self.delta = delta

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.page = max(0, min(len(self.view.pages) - 1, self.view.page + self.delta))
        self.view.build()
        await interaction.response.edit_message(view=self.view, allowed_mentions=discord.AllowedMentions.none())


class VoterListView(BaseV2LayoutView):
    def __init__(self, user_id: int, poll: VotePollRecord, lists: list[list[int]]) -> None:
        super().__init__(author_id=None, timeout=300)
        self.user_id = user_id
        self.page = 0
        self.pages: list[str] = []
        for index, voters in enumerate(lists):
            title = f"**{poll.options[index].get('emoji', BADGES[index])} {discord.utils.escape_mentions(poll.options[index].get('label', ''))}**"
            if not voters:
                self.pages.append(f"{title}\nChưa có phiếu.")
            for start in range(0, len(voters), 80):
                mentions = " ".join(f"<@{user_id}>" for user_id in voters[start:start + 80])
                self.pages.append(f"{title}\n{mentions}")
        if not self.pages:
            self.pages.append("Chưa có phiếu.")
        self.build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await notice(interaction, "Chỉ người mở danh sách được chuyển trang.", danger=True)
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await notice(interaction, "Không thể cập nhật danh sách phiếu. Hãy thử lại.", danger=True)

    def build(self) -> None:
        self.clear_items()
        rows: list[discord.ui.ActionRow[Any]] = []
        if len(self.pages) > 1:
            rows.append(discord.ui.ActionRow(VoterPageButton(-1, self.page == 0), VoterPageButton(1, self.page == len(self.pages) - 1)))
        self.add_item(ComponentV2Factory.build_container(
            title="👥 Danh sách phiếu", sections=[self.pages[self.page]], action_rows=rows,
            footer_text=f"Trang {self.page + 1}/{len(self.pages)}", accent_color=V2Palette.BRAND,
        ))
