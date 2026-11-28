from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Self, cast

import discord

from bot.database.models import ConfessionConfig, ConfessionEntry
from bot.ui.v2_factory import (
    BaseV2LayoutView,
    ComponentV2Factory,
    V2Palette,
    guild_icon_url,
    sanitize_url,
)
from bot.utils.confession_helpers import redact_user_ids, sanitize_confession_text
from bot.utils.emoji_helper import resolve_emoji_shortcodes

if TYPE_CHECKING:
    from bot.cogs.confession import Confession
    from bot.main import Moonys


async def notice(interaction: discord.Interaction, text: str) -> None:
    view = ComponentV2Factory.build_card(title="💌 Confession", sections=[text])
    if interaction.response.is_done():
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class ConfessionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"cfs_(?P<action>open|approve|reject|ban|reply):(?P<target>[a-f0-9]+)"):
    def __init__(self, action: str, target: str, label: str = "Confession", style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> None:
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"cfs_{action}:{target}"))
        self.action, self.target = action, target

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]) -> Self:
        return cls(match["action"], match["target"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = cast("Confession | None", cast("Moonys", interaction.client).get_cog("Confession"))
        if cog is None:
            await notice(interaction, "Hệ thống confession hiện không khả dụng.")
            return
        await cog.button(interaction, self.action, self.target)


def panel_view(cfg: ConfessionConfig, guild: discord.Guild) -> BaseV2LayoutView:
    thumb = guild_icon_url(guild) if cfg.panel_thumbnail_url == "server" else sanitize_url(cfg.panel_thumbnail_url)
    rows: list[discord.ui.ActionRow[Any]] = [discord.ui.ActionRow(ConfessionButton("open", str(guild.id), "✍️ Gửi confession", discord.ButtonStyle.primary))]
    return ComponentV2Factory.build_card(title=cfg.panel_title, sections=[cfg.panel_description], thumbnail_url=thumb,
        banner_url=cfg.panel_banner_url, accent_color=cfg.panel_accent_color, action_rows=rows, timeout=None)


def public_view(entry: ConfessionEntry, cfg: ConfessionConfig, guild: discord.Guild, bot: Moonys) -> BaseV2LayoutView:
    content = resolve_emoji_shortcodes(redact_user_ids(sanitize_confession_text(entry.content), entry.author_id), guild, bot=bot)
    buttons = []
    if cfg.allow_replies:
        buttons.append(ConfessionButton("reply", entry.confession_id, "💬 Trả lời ẩn danh"))
    buttons.append(ConfessionButton("open", str(guild.id), "✍️ Gửi confession mới", discord.ButtonStyle.primary))
    return ComponentV2Factory.build_card(title=f"💌 Confession #{entry.number or 0:03d}", sections=[content],
        thumbnail_url=guild_icon_url(guild), banner_url=entry.image_url if entry.image_url and str(entry.author_id) not in entry.image_url else None, accent_color=V2Palette.BRAND,
        footer_text=f"Ẩn danh với cộng đồng • {entry.reply_count} phản hồi • Mã {entry.confession_id}", brand="Moonys Confession",
        action_rows=[discord.ui.ActionRow(*buttons)], timeout=None)


def review_view(entry: ConfessionEntry) -> BaseV2LayoutView:
    meta = f"👤 Mã ẩn danh: {entry.author_hash} • 🕒 <t:{int(entry.created_at)}:R> • 🆔 `{entry.confession_id}`"
    rows: list[discord.ui.ActionRow[Any]] = []
    if entry.status == "pending" and not entry.publishing:
        rows = [discord.ui.ActionRow(
            ConfessionButton("approve", entry.confession_id, "✅ Duyệt & Đăng", discord.ButtonStyle.success),
            ConfessionButton("reject", entry.confession_id, "❌ Từ chối", discord.ButtonStyle.danger),
            ConfessionButton("ban", entry.confession_id, "🚫 Chặn tác giả", discord.ButtonStyle.secondary))]
    result = f"Trạng thái: {entry.status}" + (f" • #{entry.number:03d}" if entry.number else "")
    if entry.reviewer_id:
        result += f" • <@{entry.reviewer_id}>"
    if entry.status == "approved" and entry.public_message_id and entry.public_channel_id:
        result += f" • https://discord.com/channels/{entry.guild_id}/{entry.public_channel_id}/{entry.public_message_id}"
    if entry.status == "rejected" and entry.reject_reason:
        result += f"\nLý do: {sanitize_confession_text(entry.reject_reason, 500)}"
    return ComponentV2Factory.build_card(title="🛡️ DUYỆT CONFESSION", sections=[meta, redact_user_ids(sanitize_confession_text(entry.content), entry.author_id), result],
        banner_url=entry.image_url if entry.image_url and str(entry.author_id) not in entry.image_url else None, accent_color=V2Palette.WARNING, action_rows=rows, timeout=None)


class SubmissionModal(discord.ui.Modal, title="Gửi confession ẩn danh"):
    def __init__(self, cog: Confession, *, entry_id: str | None = None, allow_images: bool = False) -> None:
        super().__init__(timeout=300)
        self.cog, self.entry_id = cog, entry_id
        self.content_input: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Nội dung phản hồi" if entry_id else "Nội dung confession",
            style=discord.TextStyle.paragraph, min_length=2 if entry_id else 10, max_length=1000 if entry_id else 2000)
        self.add_item(self.content_input)
        self.image_input: discord.ui.TextInput[Any] | None = None
        if allow_images and not entry_id:
            self.image_input = discord.ui.TextInput(label="Link ảnh minh họa", required=False, max_length=500)
            self.add_item(self.image_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.submit(interaction, str(self.content_input), str(self.image_input).strip() if self.image_input else None, self.entry_id)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:  # type: ignore[override]
        await notice(interaction, "Không thể gửi nội dung. Vui lòng thử lại.")


class RejectModal(discord.ui.Modal, title="Từ chối confession"):
    def __init__(self, cog: Confession, entry_id: str) -> None:
        super().__init__(timeout=300)
        self.cog, self.entry_id = cog, entry_id
        self.reason: discord.ui.TextInput[Any] = discord.ui.TextInput(label="Lý do", required=False, max_length=500, style=discord.TextStyle.paragraph)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.moderate(interaction, self.entry_id, "reject", str(self.reason))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:  # type: ignore[override]
        await notice(interaction, "Không thể xử lý confession. Vui lòng thử lại.")


class SetupChannel(discord.ui.ChannelSelect["ConfessionSetup"]):
    def __init__(self, review: bool) -> None:
        self.review = review
        super().__init__(placeholder="Chọn kênh duyệt riêng tư" if review else "Chọn kênh confession công khai",
                         channel_types=[discord.ChannelType.text] if review else [discord.ChannelType.text, discord.ChannelType.news])

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        async with view.bot.locks.for_key(("confession-config", view.guild.id)):
            config = await view.bot.db.get_confession_config(view.guild.id)
            if self.review:
                config.review_channel_id = self.values[0].id
            else:
                config.public_channel_id = self.values[0].id
            await view.bot.db.upsert_confession_config(config)
            await view.build()
            await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class SetupRoles(discord.ui.RoleSelect["ConfessionSetup"]):
    def __init__(self) -> None:
        super().__init__(placeholder="Chọn role kiểm duyệt", min_values=0, max_values=10)

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if any(role.id == view.guild.id for role in self.values):
            await notice(interaction, "Không thể chọn @everyone làm role kiểm duyệt.")
            return
        async with view.bot.locks.for_key(("confession-config", view.guild.id)):
            config = await view.bot.db.get_confession_config(view.guild.id)
            config.staff_role_ids = [role.id for role in self.values]
            await view.bot.db.upsert_confession_config(config)
            await view.build()
            await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())


class SetupModal(discord.ui.Modal, title="Thiết lập confession"):
    def __init__(self, view: ConfessionSetup, appearance: bool) -> None:
        super().__init__(timeout=300)
        self.parent, self.appearance = view, appearance
        cfg = view.config
        if appearance:
            specs = [("Tiêu đề", cfg.panel_title, 200, True), ("Mô tả", cfg.panel_description, 1500, True),
                     ("Màu hex", f"{cfg.panel_accent_color:06X}", 7, True), ("Ảnh thu nhỏ (server hoặc URL)", cfg.panel_thumbnail_url or "", 500, False),
                     ("Banner URL", cfg.panel_banner_url or "", 500, False)]
        else:
            specs = [("Cooldown giây (10–3600)", str(cfg.cooldown_seconds), 4, True),
                     ("Tuổi tài khoản ngày (0–365)", str(cfg.min_account_days), 3, True),
                     ("Từ cấm, cách nhau bằng dấu phẩy", ", ".join(cfg.blocked_words), 1000, False)]
        self.inputs: list[discord.ui.TextInput[Any]] = []
        for label, value, limit, required in specs:
            item: discord.ui.TextInput[Any] = discord.ui.TextInput(label=label, default=value or None, max_length=limit, required=required)
            self.inputs.append(item)
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.parent
        if not await view.authorized(interaction):
            return
        values = [str(item).strip() for item in self.inputs]
        async with view.bot.locks.for_key(("confession-config", view.guild.id)):
            cfg = await view.bot.db.get_confession_config(view.guild.id)
            try:
                if self.appearance:
                    title, description, color, thumb, banner = values
                    if not title or not description or not re.fullmatch(r"#?[0-9a-fA-F]{6}", color):
                        raise ValueError
                    if (thumb and thumb != "server" and not sanitize_url(thumb)) or (banner and not sanitize_url(banner)):
                        raise ValueError
                    cfg.panel_title, cfg.panel_description, cfg.panel_accent_color = title, description, int(color.lstrip("#"), 16)
                    cfg.panel_thumbnail_url, cfg.panel_banner_url = thumb or None, banner or None
                else:
                    cooldown, days = int(values[0]), int(values[1])
                    if not 10 <= cooldown <= 3600 or not 0 <= days <= 365:
                        raise ValueError
                    cfg.cooldown_seconds, cfg.min_account_days = cooldown, days
                    cfg.blocked_words = [word.strip()[:100] for word in values[2].split(",") if word.strip()][:100]
            except ValueError:
                await notice(interaction, "Thiết lập không hợp lệ. Hãy kiểm tra lại.")
                return
            await view.bot.db.upsert_confession_config(cfg)
            await view.build()
            await interaction.response.edit_message(view=view, allowed_mentions=discord.AllowedMentions.none())

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:  # type: ignore[override]
        await notice(interaction, "Không thể lưu thiết lập.")


class SetupAction(discord.ui.Button["ConfessionSetup"]):
    def __init__(self, action: str, label: str) -> None:
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        view = self.view
        if self.action in ("filters", "appearance"):
            await interaction.response.send_modal(SetupModal(view, self.action == "appearance"))
            return
        await interaction.response.defer()
        async with view.bot.locks.for_key(("confession-config", view.guild.id)):
            cfg = await view.bot.db.get_confession_config(view.guild.id)
            if self.action == "create":
                everyone = view.guild.default_role
                me = view.guild.me
                if me is None:
                    raise ValueError("Không tìm thấy bot trong server.")
                public_overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {everyone: discord.PermissionOverwrite(view_channel=True, send_messages=False),
                                     me: discord.PermissionOverwrite(view_channel=True, send_messages=True, create_public_threads=True, send_messages_in_threads=True)}
                private_overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {everyone: discord.PermissionOverwrite(view_channel=False),
                                      me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)}
                for role_id in cfg.staff_role_ids:
                    role = view.guild.get_role(role_id)
                    if role is not None and role != everyone:
                        private_overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
                public = await view.guild.create_text_channel("💌・confession", overwrites=public_overwrites, reason="Moonys • confession")
                private = None
                try:
                    private = await view.guild.create_text_channel("🛡️・duyet-confession", overwrites=private_overwrites, reason="Moonys • confession")
                    cfg.public_channel_id, cfg.review_channel_id = public.id, private.id
                    await view.bot.db.upsert_confession_config(cfg)
                except Exception:
                    if private is not None:
                        await private.delete(reason="Moonys • hoàn tác")
                    await public.delete(reason="Moonys • hoàn tác")
                    raise
            elif self.action == "publish":
                await view.cog.publish_panel(view.guild, cfg, interaction.channel)
            else:
                field = {"approval": "require_approval", "replies": "allow_replies", "images": "allow_images", "enabled": "enabled"}[self.action]
                setattr(cfg, field, not getattr(cfg, field))
                await view.bot.db.upsert_confession_config(cfg)
            await view.build()
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())


class ConfessionSetup(BaseV2LayoutView):
    def __init__(self, cog: Confession, guild: discord.Guild, actor_id: int) -> None:
        super().__init__(author_id=actor_id, timeout=600)
        self.cog, self.bot, self.guild = cog, cog.bot, guild
        self.config = ConfessionConfig(guild.id)

    async def authorized(self, interaction: discord.Interaction) -> bool:
        from bot.utils.checks import check_guild_owner
        if interaction.user.id != self.author_id or not await check_guild_owner(self.bot, self.guild, interaction.user):
            await notice(interaction, "Chỉ chủ server hoặc chủ bot đã mở bảng được thao tác.")
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.authorized(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await notice(interaction, "Không thể cập nhật thiết lập. Kiểm tra quyền của bot và kênh.")

    async def build(self) -> None:
        self.config = await self.bot.db.get_confession_config(self.guild.id)
        cfg = self.config
        public = f"<#{cfg.public_channel_id}>" if cfg.public_channel_id else "—"
        review = f"<#{cfg.review_channel_id}>" if cfg.review_channel_id else "—"
        roles = ", ".join(f"<@&{role}>" for role in cfg.staff_role_ids) or "—"
        text = (f"{'🟢 ĐANG BẬT' if cfg.enabled else '🔴 ĐANG TẮT'}\nCông khai: {public} • Duyệt: {review}\n"
                f"Staff: {roles}\nDuyệt trước: {'BẬT' if cfg.require_approval else 'TẮT'} • Phản hồi: {'BẬT' if cfg.allow_replies else 'TẮT'} • Ảnh: {'BẬT' if cfg.allow_images else 'TẮT'}\n"
                f"Cooldown: {cfg.cooldown_seconds}s • Tuổi tài khoản: {cfg.min_account_days} ngày • #{cfg.counter:03d} • Bị chặn: {len(cfg.banned_user_ids)}")
        rows: list[discord.ui.ActionRow[Any]] = [discord.ui.ActionRow(SetupChannel(False)), discord.ui.ActionRow(SetupChannel(True)), discord.ui.ActionRow(SetupRoles()),
            discord.ui.ActionRow(SetupAction("create", "⚡ Tự tạo"), SetupAction("approval", "🛡️ Duyệt"), SetupAction("replies", "💬 Phản hồi"), SetupAction("images", "🖼️ Ảnh"), SetupAction("enabled", "🔘 Bật / Tắt")),
            discord.ui.ActionRow(SetupAction("filters", "⚙️ Bộ lọc"), SetupAction("appearance", "🎨 Giao diện"), SetupAction("publish", "🚀 Đăng panel"))]
        self.clear_items()
        self.add_item(ComponentV2Factory.build_container(title="💌 Thiết lập confession", sections=[text], action_rows=rows))
