from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands

from bot.utils.checks import MoonCog, guild_of, is_guild_owner, require_guild_owner
from bot.utils.discord_io import Problem, acknowledge, api, respond
from bot.utils.embed_factory import EmbedFactory, Tone

if TYPE_CHECKING:
    from bot.main import Moonys


class Admin(MoonCog):
    @app_commands.command(
        name="say",
        description="Send a natural message or branded Embed as Moonys BOT.",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @is_guild_owner()
    @app_commands.describe(
        message="Content the bot will send",
        channel="Target channel (defaults to current channel)",
        use_embed="Wrap the message inside an EmbedFactory Embed",
        title="Optional Embed title (used when use_embed is True)",
        reply_to_message_id="Optional message ID in the target channel to reply to",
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

        content = message.strip()
        if not content:
            raise Problem("Message content cannot be empty.")
        limit = 4096 if use_embed else 2000
        if len(content) > limit:
            raise Problem(f"Message exceeds the {limit:,}-character Discord limit.")

        target_channel = channel or interaction.channel
        if not isinstance(target_channel, (discord.TextChannel, discord.Thread)):
            raise Problem("Choose a text channel or thread to send the message.")

        reply_id: int | None = None
        if reply_to_message_id is not None and reply_to_message_id.strip():
            cleaned = reply_to_message_id.strip()
            if not cleaned.isdigit():
                raise Problem("Enter a valid numeric message ID to reply to.")
            reply_id = int(cleaned)

        await acknowledge(interaction, private=True)

        send_kwargs: dict[str, Any] = {
            "allowed_mentions": discord.AllowedMentions(
                everyone=False, roles=False, users=True, replied_user=True
            ),
        }
        if reply_id is not None:
            target_msg = await api(
                "Fetch message to reply to",
                target_channel.fetch_message(reply_id),
            )
            send_kwargs["reference"] = target_msg.to_reference(fail_if_not_exists=True)

        if use_embed:
            embed_title = title.strip()[:256] if title and title.strip() else ""
            send_kwargs["embed"] = EmbedFactory.build(embed_title, content, Tone.BRAND)
        else:
            send_kwargs["content"] = content

        sent = await api("Send message as bot", target_channel.send(**send_kwargs))
        await respond(
            interaction,
            "Message sent",
            f"Delivered to {target_channel.mention} • [Jump to message]({sent.jump_url})",
            Tone.SUCCESS,
            private=True,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Admin(bot))
