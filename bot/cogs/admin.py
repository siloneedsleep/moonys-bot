from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_guild_owner,
    require_guild_owner,
)
from bot.utils.discord_io import Problem, acknowledge, api, respond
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
            send_kwargs["embed"] = EmbedFactory.build(
                embed_title, content, Tone.BRAND, lang=lang
            )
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


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Admin(bot))
