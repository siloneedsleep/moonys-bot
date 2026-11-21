from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.cogs.giveaway import validate_image_url
from bot.ui.embed_builder_v2 import EmbedBuilderView
from bot.ui.views import rules_view
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, api, log_event, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import (
    SUPPORTED_LANGUAGES,
    guild_lang,
    next_lang,
    normalize_lang,
    t,
)

if TYPE_CHECKING:
    from bot.main import Moonys

LANG_CHOICES = [
    app_commands.Choice(name="🇻🇳 Tiếng Việt (vi)", value="vi"),
    app_commands.Choice(name="🇬🇧 English (en)", value="en"),
]


class Admin(MoonCog):
    async def _apply_language(
        self,
        target: commands.Context[Any] | discord.Interaction,
        lang: str | None,
    ) -> None:
        guild = guild_of(target)
        actor = (
            target.user if isinstance(target, discord.Interaction) else target.author
        )
        await require_guild_owner(self.bot, guild, actor)
        config = await self.bot.db.config(guild.id)
        if lang is not None:
            cleaned = lang.strip().lower()
            if cleaned not in SUPPORTED_LANGUAGES:
                raise Problem.from_key("lang.err.invalid")
            chosen = normalize_lang(cleaned)
        else:
            chosen = next_lang(config.language)
        await self.bot.db.configure(guild.id, language=chosen)
        await respond(
            target,
            t(chosen, "lang.title"),
            t(
                chosen,
                "lang.updated",
                language=t(chosen, f"lang.name.{chosen}"),
                code=chosen,
            ),
            Tone.SUCCESS,
            lang=chosen,
        )

    @hybrid(name="language", aliases=["lang"])
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.choices(lang=LANG_CHOICES)
    @app_commands.describe(
        lang="Chọn vi (Tiếng Việt) hoặc en (English); bỏ trống để đảo ngôn ngữ"
    )
    async def language(
        self,
        ctx: commands.Context[Any],
        lang: str | None = None,
    ) -> None:
        """Chuyển đổi ngôn ngữ server giữa Tiếng Việt (vi) và English (en)."""
        await self._apply_language(ctx, lang)

    @app_commands.command(
        name="lang",
        description="Lệnh tắt chuyển đổi ngôn ngữ server giữa Tiếng Việt (vi) và English (en).",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.choices(lang=LANG_CHOICES)
    @app_commands.describe(
        lang="Chọn vi (Tiếng Việt) hoặc en (English); bỏ trống để đảo ngôn ngữ"
    )
    async def lang_slash(
        self,
        interaction: discord.Interaction,
        lang: str | None = None,
    ) -> None:
        await self._apply_language(interaction, lang)

    @app_commands.command(
        name="say",
        description="Gửi tin nhắn văn bản hoặc Embed dưới danh nghĩa Moonys BOT.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        message="Nội dung tin nhắn bot sẽ gửi",
        channel="Kênh đích để gửi (mặc định là kênh hiện tại)",
        use_embed="Bọc nội dung trong Embed có giao diện Moonys",
        title="Tiêu đề Embed tùy chọn (dùng khi bật use_embed)",
        reply_to_message_id="ID tin nhắn cần trả lời trong kênh đích (tùy chọn)",
    )
    async def say(
        self,
        interaction: discord.Interaction,
        message: str,
        channel: discord.TextChannel | None = None,
        use_embed: bool = False,
        title: str | None = None,
        reply_to_message_id: str | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)

        content = message.strip()
        if not content:
            raise Problem.from_key("say.err.empty")
        limit = 4096 if use_embed else 2000
        if len(content) > limit:
            raise Problem.from_key("say.err.too_long", limit=limit)

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        reply_id: int | None = None
        if reply_to_message_id is not None and reply_to_message_id.strip():
            cleaned = reply_to_message_id.strip()
            if not cleaned.isdigit():
                raise Problem.from_key("say.err.reply_id")
            reply_id = int(cleaned)

        await acknowledge(interaction, private=True)

        send_kwargs: dict[str, Any] = {
            "allowed_mentions": discord.AllowedMentions(
                everyone=False, roles=False, users=True, replied_user=True
            ),
        }
        if reply_id is not None:
            target_msg = await api(
                "Tải tin nhắn cần trả lời",
                target_channel.fetch_message(reply_id),
            )
            send_kwargs["reference"] = target_msg.to_reference(fail_if_not_exists=True)

        if use_embed:
            embed_title = title.strip()[:256] if title and title.strip() else ""
            embed = EmbedFactory.build(embed_title, content, Tone.BRAND, lang=lang)
            if guild.icon:
                embed.set_thumbnail(url=guild.icon.url)
            send_kwargs["embed"] = embed
        else:
            send_kwargs["content"] = content

        sent = await api(
            "Gửi tin nhắn dưới danh nghĩa bot", target_channel.send(**send_kwargs)
        )
        await respond(
            interaction,
            t(lang, "say.sent_title"),
            t(lang, "say.sent_body", channel=target_channel.mention, url=sent.jump_url),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @app_commands.command(
        name="rules",
        description="Đăng bảng Nội quy cộng đồng Moonys kèm avatar server và nút xác minh.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        channel="Kênh đăng bảng Nội quy (mặc định là kênh hiện tại)",
        banner_url="URL ảnh banner lớn ở chân Embed (tùy chọn)",
        verify_role="Role tự động cấp khi thành viên bấm đồng ý Nội quy (tùy chọn)",
    )
    async def rules(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
        banner_url: str | None = None,
        verify_role: discord.Role | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        valid_banner = validate_image_url(banner_url)
        if verify_role is not None and (
            verify_role.is_default()
            or verify_role.managed
            or not verify_role.is_assignable()
        ):
            raise Problem.from_key("rules.err.invalid_role")

        await acknowledge(interaction, private=True)

        embed = EmbedFactory.build(
            t(lang, "rules.embed.title"),
            t(lang, "rules.embed.description"),
            Tone.BRAND,
            lang=lang,
        )
        bot_avatar = (
            self.bot.user.display_avatar.url if self.bot.user is not None else None
        )
        thumb_url = guild.icon.url if guild.icon else bot_avatar
        if thumb_url:
            embed.set_thumbnail(url=thumb_url)
        embed.set_author(name=t(lang, "rules.embed.author", guild=guild.name.upper()))
        if valid_banner:
            embed.set_image(url=valid_banner)
        embed.set_footer(
            text=t(lang, "rules.embed.footer", guild=guild.name),
            icon_url=bot_avatar,
        )

        send_kwargs: dict[str, Any] = {"embed": embed}
        if verify_role is not None:
            send_kwargs["view"] = rules_view(verify_role.id, lang=lang)

        sent = await api("Đăng bảng Nội quy", target_channel.send(**send_kwargs))
        role_note = (
            t(lang, "rules.sent_role_note", role=verify_role.mention)
            if verify_role is not None
            else ""
        )
        await respond(
            interaction,
            t(lang, "rules.sent_title"),
            t(
                lang,
                "rules.sent_body",
                channel=target_channel.mention,
                url=sent.jump_url,
                role_note=role_note,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    async def handle_rules_agree(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        role_id: int,
    ) -> None:
        await acknowledge(interaction, private=True)
        lang = await guild_lang(self.bot, guild.id)
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else await api(
                "Tải thông tin thành viên", guild.fetch_member(interaction.user.id)
            )
        )
        role = guild.get_role(role_id)
        if (
            role is None
            or role.is_default()
            or role.managed
            or not role.is_assignable()
        ):
            raise Problem.from_key("rules.err.role_unavailable")

        if role in member.roles:
            await respond(
                interaction,
                t(lang, "rules.already_verified_title"),
                t(lang, "rules.already_verified_body", role=role.mention),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        await api(
            "Cấp role xác minh Nội quy",
            member.add_roles(role, reason="Thành viên đồng ý Nội quy cộng đồng"),
        )
        await respond(
            interaction,
            t(lang, "rules.verified_title"),
            t(lang, "rules.verified_body", role=role.mention),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @app_commands.command(
        name="embed",
        description="Mở trình thiết kế Embed tương tác Components V2 kèm xem trước trực tiếp.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        channel="Kênh đích để đăng Embed sau khi hoàn tất (mặc định là kênh hiện tại)"
    )
    async def embed_builder(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = guild_of(interaction)
        await require_guild_owner(self.bot, guild, interaction.user)
        lang = await guild_lang(self.bot, guild.id)
        target_channel = channel or interaction.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem.from_key("say.err.channel_type")

        await api(
            "Mở trình thiết kế Embed",
            interaction.response.defer(ephemeral=True, thinking=True),
        )
        view = EmbedBuilderView(
            self.bot,
            guild,
            interaction.user.id,
            target_channel,
            lang=lang,
        )
        sent = await api(
            "Hiển thị trình thiết kế Embed",
            interaction.edit_original_response(view=view),
        )
        view.message = sent

    @hybrid(name="addrole")
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        member="Thành viên cần cấp role",
        role="Role muốn cấp cho thành viên",
        reason="Lý do cấp role lưu trong Audit Log (tùy chọn)",
    )
    async def addrole(
        self,
        ctx: commands.Context[Any],
        member: discord.Member,
        role: discord.Role,
        *,
        reason: str | None = None,
    ) -> None:
        """Cấp một role cho thành viên trong server."""
        guild = guild_of(ctx)
        await require_guild_owner(self.bot, guild, ctx.author)
        config = await self.bot.db.config(guild.id)
        lang = config.language

        if role.is_default():
            raise Problem.from_key("addrole.err.everyone")
        if role.managed:
            raise Problem.from_key("addrole.err.managed")
        if not role.is_assignable():
            raise Problem.from_key("addrole.err.hierarchy", role=role.mention)

        await acknowledge(ctx, private=True)
        if role in member.roles:
            await respond(
                ctx,
                t(lang, "addrole.already_title"),
                t(
                    lang,
                    "addrole.already_body",
                    member=member.mention,
                    role=role.mention,
                ),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        clean_reason = (reason or "").strip()[:300]
        audit_reason = (
            f"Cấp bởi {ctx.author} ({ctx.author.id}): {clean_reason}"
            if clean_reason
            else f"Cấp bởi {ctx.author} ({ctx.author.id})"
        )[:512]
        await api(
            "Cấp role cho thành viên",
            member.add_roles(role, reason=audit_reason),
        )

        reason_line = (
            t(lang, "addrole.reason_line", reason=clean_reason) if clean_reason else ""
        )
        body = t(
            lang,
            "addrole.done_body",
            member=member.mention,
            role=role.mention,
            actor=ctx.author.mention,
            reason_line=reason_line,
        )
        if config.logs:
            await log_event(
                guild,
                config.logs,
                t(lang, "addrole.done_title"),
                body,
                Tone.BRAND,
                lang=lang,
            )
        await respond(
            ctx,
            t(lang, "addrole.done_title"),
            body,
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Admin(bot))
