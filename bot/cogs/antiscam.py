from __future__ import annotations

import logging
import re
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from bot.database.models import Appeal, LockdownSnapshot
from bot.ui.views import IncidentButton, MoonModal, incident_view
from bot.utils.checks import MoonCog, staff
from bot.utils.discord_io import (
    Problem,
    acknowledge,
    api,
    attempt,
    log_event,
    respond,
)
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.security_helpers import resolve_member

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
RISK = re.compile(
    r"mr\W*beast|nitro|steam|crypto|gift|airdrop|@everyone|@here|(?:https?|hxxps?|ftp)://|www\.|(?:[\w-]+\.)+[a-z]{2,63}\b",
    re.IGNORECASE,
)
WARNING = (
    "Do not chat, post links, or forward messages here. This channel catches compromised accounts. "
    "Posting a link, attachment, mass mention, or scam keyword results in a ban. "
    "Other messages receive a 24-hour timeout. Use the appeal button in your DMs if you made a mistake."
)


def suspicious(message: discord.Message) -> bool:
    parts: list[discord.Message | discord.MessageSnapshot] = [
        message,
        *message.message_snapshots,
    ]
    for part in parts:
        if part.attachments or getattr(part, "mention_everyone", False):
            return True
        contents = [
            part.content,
            *(str(embed.to_dict()) for embed in part.embeds),
            *(str(component.to_dict()) for component in part.components),
        ]
        if any(RISK.search(value.replace("\u200b", "")) for value in contents):
            return True
    return False


class AppealModal(MoonModal, title="Request a timeout review"):
    verification: discord.ui.TextInput = discord.ui.TextInput(
        label="Type APPEAL to confirm", max_length=12
    )
    statement: discord.ui.TextInput = discord.ui.TextInput(
        label="What happened?",
        style=discord.TextStyle.paragraph,
        min_length=5,
        max_length=800,
    )

    def __init__(
        self, cog: Antiscam, guild: discord.Guild, button: IncidentButton
    ) -> None:
        super().__init__(timeout=300)
        self.cog, self.guild, self.button = cog, guild, button

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, True)
        if self.verification.value.strip().upper() != "APPEAL":
            raise Problem("Open the appeal form again and type APPEAL to confirm.")
        async with self.cog.bot.locks.for_key(
            ("appeal", self.guild.id, interaction.user.id)
        ):
            appeal = await self.cog.pending(self.guild, interaction, self.button)
            config = await self.cog.bot.db.config(self.guild.id)
            body = f"Member <@{appeal.id}> • trap message {appeal.incident}\n{self.statement.value}"
            delivered = False
            for channel in dict.fromkeys((config.alerts, config.logs)):
                if await log_event(
                    self.guild, channel, "Timeout appeal", body, Tone.WARN
                ):
                    delivered = True
                    break
            if not delivered:
                owner = await resolve_member(self.guild, self.guild.owner_id)
                await api(
                    "Deliver appeal to owner",
                    owner.send(
                        embed=EmbedFactory.build("Timeout appeal", body, Tone.WARN)
                    ),
                )
            appeal.submitted = True
            await self.cog.bot.db.save(appeal)
        await respond(
            interaction,
            "Appeal submitted",
            "Staff received your statement and can review the timeout.",
            Tone.SUCCESS,
            private=True,
        )


class Antiscam(MoonCog):
    async def ensure_trap(
        self,
        guild: discord.Guild,
        *,
        selected: int = 0,
        create: bool = False,
    ) -> discord.TextChannel | None:
        async with self.bot.locks.for_key(("trap", guild.id)):
            config = await self.bot.db.config(guild.id)
            key = selected or config.trap
            if not key and not create:
                return None
            channel: discord.abc.GuildChannel | discord.Thread | None = (
                guild.get_channel(key)
            )
            if key and channel is None:
                try:
                    channel = await api("Find honeypot", guild.fetch_channel(key))
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound) or selected:
                        raise
            if channel is not None and not isinstance(channel, discord.TextChannel):
                raise Problem("The honeypot must be a text channel.")
            if channel is None:
                channel = await api(
                    "Create honeypot",
                    guild.create_text_channel(
                        "🚫・anti-scam-trap", position=0, reason="Moonys honeypot"
                    ),
                )
                await self.bot.db.configure(guild.id, trap=channel.id, trap_warning=0)
                await api(
                    "Position honeypot",
                    channel.move(beginning=True, reason="Moonys honeypot"),
                )
            if selected and selected != config.trap:
                await self.bot.db.configure(guild.id, trap=channel.id, trap_warning=0)
            overwrites = channel.overwrites
            overwrites.setdefault(
                guild.default_role, discord.PermissionOverwrite()
            ).update(view_channel=True, send_messages=True)
            for role_id in config.staff_roles:
                role = guild.get_role(role_id)
                if role:
                    overwrites.setdefault(role, discord.PermissionOverwrite()).update(
                        send_messages=False
                    )
            overwrites.setdefault(guild.me, discord.PermissionOverwrite()).update(
                view_channel=True,
                send_messages=True,
                embed_links=True,
                read_message_history=True,
                manage_messages=True,
            )
            async with self.bot.locks.for_key(("panic", guild.id)):
                panic = await self.bot.db.find(LockdownSnapshot, guild.id)
                if not panic and overwrites != channel.overwrites:
                    await api(
                        "Configure honeypot",
                        channel.edit(overwrites=overwrites, reason="Moonys honeypot"),
                    )
            warning = config.trap_warning if channel.id == config.trap else 0
            if warning:
                try:
                    await api("Verify honeypot warning", channel.fetch_message(warning))
                    return channel
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound):
                        raise
            message = await api(
                "Post honeypot warning",
                channel.send(
                    embed=EmbedFactory.build(
                        "🚫 Anti-scam trap • Do not post", WARNING, Tone.DANGER
                    )
                ),
            )
            await self.bot.db.configure(
                guild.id, trap=channel.id, trap_warning=message.id
            )
            return channel

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            try:
                await self.ensure_trap(guild)
            except Problem as exc:
                log.warning("Honeypot in %s: %s", guild.id, exc)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        config = await self.bot.db.config(channel.guild.id)
        if config.trap == channel.id:
            await self.ensure_trap(channel.guild)

    async def warning_deleted(
        self, guild_id: int | None, channel: int, ids: set[int]
    ) -> None:
        guild = self.bot.get_guild(guild_id) if guild_id else None
        if guild:
            config = await self.bot.db.config(guild.id)
            if config.trap == channel and config.trap_warning in ids:
                await self.ensure_trap(guild)

    @commands.Cog.listener()
    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        await self.warning_deleted(
            payload.guild_id, payload.channel_id, {payload.message_id}
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        await self.warning_deleted(
            payload.guild_id, payload.channel_id, payload.message_ids
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        member, guild = message.author, message.guild
        if not guild or member.id == guild.me.id:
            return
        config = await self.bot.db.config(guild.id)
        if message.channel.id != config.trap:
            return
        if message.webhook_id:
            await attempt("Delete webhook honeypot message", message.delete())
            await log_event(
                guild,
                config.logs,
                "Webhook in honeypot",
                f"Webhook {message.webhook_id} • message {message.id}",
                Tone.WARN,
            )
            return
        if not isinstance(member, discord.Member) or staff(member, config):
            return
        await attempt("Delete honeypot message", message.delete())
        evidence = f"{member.mention} • channel <#{config.trap}> • message {message.id}"
        if suspicious(message):
            ok = await attempt(
                "Ban honeypot account",
                guild.ban(
                    member,
                    delete_message_seconds=86400,
                    reason=f"High-risk honeypot post {message.id}",
                ),
            )
            await log_event(
                guild,
                config.logs,
                "Honeypot ban" if ok else "Honeypot ban failed",
                evidence,
            )
            return
        until = discord.utils.utcnow() + timedelta(hours=24)
        ok = await attempt(
            "Timeout honeypot account",
            member.timeout(until, reason=f"Plain honeypot post {message.id}"),
        )
        await log_event(
            guild,
            config.logs,
            "Honeypot timeout" if ok else "Honeypot timeout failed",
            evidence,
            Tone.WARN,
        )
        if ok:
            async with self.bot.locks.for_key(("appeal", guild.id, member.id)):
                await self.bot.db.save(
                    Appeal(
                        guild.id,
                        member.id,
                        incident=message.id,
                        expires=int(until.timestamp()),
                    )
                )
            await attempt(
                "DM timeout appeal",
                member.send(
                    embed=EmbedFactory.build(
                        "24-hour timeout",
                        f"You posted in the anti-scam trap in **{guild.name}**. Your timeout ends <t:{int(until.timestamp())}:R>. Request staff review below.",
                        Tone.WARN,
                    ),
                    view=incident_view(guild.id, member.id, message.id, "appeal"),
                ),
            )

    async def pending(
        self,
        guild: discord.Guild,
        interaction: discord.Interaction,
        button: IncidentButton,
    ) -> Appeal:
        if interaction.user.id != button.subject:
            raise Problem("Only the timed-out member can submit an appeal.")
        appeal = await self.bot.db.find(Appeal, guild.id, button.subject)
        if (
            not appeal
            or appeal.incident != button.incident
            or appeal.expires <= time.time()
            or appeal.submitted
        ):
            raise Problem("This appeal expired or has already been submitted.")
        return appeal

    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None:
        await self.pending(guild, interaction, button)
        await api(
            "Open appeal form",
            interaction.response.send_modal(AppealModal(self, guild, button)),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Antiscam(bot))
