from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from bot.cogs.quarantine import Quarantine
from bot.database.models import Appeal, GuildConfig, LockdownSnapshot
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, guild_icon_url
from bot.ui.views import IncidentButton, MoonModal, incident_v2_view
from bot.utils.checks import MoonCog, is_bot_owner_id, staff
from bot.utils.discord_io import (
    Problem,
    acknowledge,
    api,
    attempt,
    log_event,
    respond,
)
from bot.utils.embed_factory import Tone
from bot.utils.guild_guard import is_allowed_guild
from bot.utils.i18n import DEFAULT_LANGUAGE, t
from bot.utils.security_helpers import (
    is_trusted_system_actor,
    resolve_member,
    system_bot_ids,
    trusted_owner_ids,
)

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
TRAP_CHANNEL_NAME = "🚫・anti-scam-trap"
SPAM_WINDOW = 15.0
SPAM_MIN_CHANNELS = 3
IMPERSONATION_COOLDOWN = 600.0

ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\u034f]")
NON_ALNUM = re.compile(r"[^a-z0-9]")
MENTION_TAG = re.compile(r"<(?:@[!&]?|#)\d+>")
DISCORD_INVITES = re.compile(
    r"(?<![\w.@/-])(?:https?://)?(?:www\.)?(?:discord\.gg/|discord(?:app)?\.com/invite/)([a-zA-Z0-9_-]{1,32})(?![\w-])",
    re.IGNORECASE,
)
EVERYONE_MENTION = re.compile(r"(?<!\w)@(?:everyone|here)\b", re.IGNORECASE)
WHITESPACE = re.compile(r"\s+")
TRAILING_NOISE = re.compile(r"(?:[\s._-]*\d{1,6})+$")

HOMOGLYPHS = str.maketrans(
    {
        "а": "a",
        "е": "e",
        "ё": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "х": "x",
        "у": "y",
        "і": "i",
        "ї": "i",
        "ј": "j",
        "ѕ": "s",
        "к": "k",
        "м": "m",
        "н": "h",
        "т": "t",
        "в": "b",
        "ԁ": "d",
        "ո": "n",
        "ӏ": "l",
        "ѵ": "v",
        "ԝ": "w",
        "զ": "q",
        "ɡ": "g",
        "α": "a",
        "β": "b",
        "ε": "e",
        "η": "n",
        "ι": "i",
        "κ": "k",
        "μ": "m",
        "ν": "v",
        "ο": "o",
        "ρ": "p",
        "τ": "t",
        "υ": "u",
        "χ": "x",
        "ω": "w",
        "ı": "i",
        "ł": "l",
        "ø": "o",
        "đ": "d",
        "ß": "s",
        "ɑ": "a",
        "ⅼ": "l",
        "ⅰ": "i",
        "ⅴ": "v",
        "ⅹ": "x",
    }
)
LEET = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "8": "b",
        "@": "a",
        "$": "s",
        "!": "i",
        "|": "l",
        "¡": "i",
    }
)

URL_OR_INVITE = re.compile(
    r"(?:https?|hxxps?|ftp)://|www\.|(?:discord\.gg|discord(?:app)?\.com/invite|dsc\.gg)/|"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:com|net|org|gg|xyz|io|co|me|gift|ru|tk|ml|ga|cf|gq|top|club|site|online|live|vip|store|shop|app|info|biz|cc|ly|to|tv|pw|pro|click|link|fun|win|bet|casino|money|cash|trade)\b",
    re.IGNORECASE,
)
TRAP_LINK_OR_MENTION = re.compile(
    r"@everyone|@here|(?:https?|hxxps?|ftp)://|www\.|(?:[\w-]+\.)+[a-z]{2,63}\b",
    re.IGNORECASE,
)
TRAP_KEYWORDS = re.compile(
    r"mrbeast|nitro|steam|crypto|gift|airdrop|discordnitro|discordgift|steamcommunity|dlscord",
    re.IGNORECASE,
)
PHISHING_LOOKALIKE = re.compile(
    r"st[e3][a4](?:rn|nn)commun\w*|st[e3][a4]mcornmun\w*|st[e3][a4]mcommun[l1]ty|st3amcommun\w*|"
    r"d[1l]sc[o0]rd|disc0rd|d[i1l]scr[o0]d|d[i1l]sc[o0]rcl|"
    r"d[i1l]sc[o0]rd[-_]+n[i1l]tr[o0]|d[i1l]sc[o0]rd[-_]+g[i1l]ft|d[i1l]sc[o0]rdn[i1l]tr[o0]|"
    r"n[i1l]tr[o0][-_]+g[i1l]ft|n[i1l]tr[o0][-_]+fr[e3]{2}|st[e3][a4]m[-_]+g[i1l]ft|"
    r"steamcommunity[-_]+(?:gift|nitro|trade|free|drop)",
    re.IGNORECASE,
)
MRBEAST_LURE = re.compile(
    r"\b(?:casino|promo|code|bonus|withdraw|claim|crypto|btc|eth|usdt?|giveaway|gift|airdrop|free|prize|deposit|reward)\b|\$\s*\d+",
    re.IGNORECASE,
)
GENERIC_PHISH_LURE = re.compile(
    r"freenitro|nitrogift|steamgift|airdrop|cryptogiveaway|bonuscode|claimyour(?:free|gift|nitro|prize|reward)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class NormalizedText:
    raw_lower: str
    folded: str
    leet: str
    compact: str


def normalize_text(text: str) -> NormalizedText:
    raw_lower = text.lower()
    cleaned = ZERO_WIDTH.sub("", text)
    nfkc = unicodedata.normalize("NFKC", cleaned).lower()
    stripped = "".join(
        ch
        for ch in unicodedata.normalize("NFD", nfkc)
        if unicodedata.category(ch) != "Mn"
    )
    folded = stripped.translate(HOMOGLYPHS)
    leet = folded.translate(LEET).replace("rn", "m").replace("vv", "w")
    compact = NON_ALNUM.sub("", leet)
    return NormalizedText(
        raw_lower=raw_lower, folded=folded, leet=leet, compact=compact
    )


def canonical_name(name: str) -> str:
    return normalize_text(name).compact


def _dict_strings(obj: Any) -> list[str]:
    result: list[str] = []
    if isinstance(obj, str):
        if obj:
            result.append(obj)
    elif isinstance(obj, dict):
        for key, value in obj.items():
            if key in ("type", "color", "width", "height", "style", "custom_id"):
                continue
            result.extend(_dict_strings(value))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            result.extend(_dict_strings(item))
    return result


def _extract_part_texts(part: discord.Message | discord.MessageSnapshot) -> list[str]:
    texts: list[str] = []
    if part.content:
        texts.append(part.content)
    for embed in part.embeds:
        texts.extend(_dict_strings(embed.to_dict()))
    for component in part.components:
        texts.extend(_dict_strings(component.to_dict()))
    for attachment in part.attachments:
        filename = getattr(attachment, "filename", "")
        if filename:
            texts.append(filename)
    return texts


def suspicious(message: discord.Message) -> bool:
    parts: list[discord.Message | discord.MessageSnapshot] = [
        message,
        *message.message_snapshots,
    ]
    for part in parts:
        if part.attachments or getattr(part, "mention_everyone", False):
            return True
        for text in _extract_part_texts(part):
            norm = normalize_text(text)
            if (
                TRAP_LINK_OR_MENTION.search(norm.folded)
                or TRAP_KEYWORDS.search(norm.folded)
                or TRAP_KEYWORDS.search(norm.leet)
                or TRAP_KEYWORDS.search(norm.compact)
                or PHISHING_LOOKALIKE.search(norm.folded)
            ):
                return True
    return False


def server_scam_reason(
    message: discord.Message, lang: str = DEFAULT_LANGUAGE
) -> str | None:
    parts: list[tuple[bool, discord.Message | discord.MessageSnapshot]] = [
        (False, message),
        *((True, snap) for snap in message.message_snapshots),
    ]
    for is_forwarded, part in parts:
        suffix = t(lang, "antiscam.scam.forwarded_suffix") if is_forwarded else ""
        texts = _extract_part_texts(part)
        if not texts:
            continue
        combined = "\n".join(texts)
        norm = normalize_text(combined)
        has_delivery = bool(
            part.attachments
            or getattr(part, "mention_everyone", False)
            or URL_OR_INVITE.search(norm.folded)
            or URL_OR_INVITE.search(norm.leet)
        )

        if PHISHING_LOOKALIKE.search(norm.folded):
            return t(lang, "antiscam.scam.lookalike", suffix=suffix)

        if "mrbeast" in norm.compact:
            if "mrbeast" not in norm.raw_lower:
                return t(lang, "antiscam.scam.mrbeast_obfuscated", suffix=suffix)
            if (
                has_delivery
                or MRBEAST_LURE.search(norm.folded)
                or MRBEAST_LURE.search(norm.leet)
            ):
                return t(lang, "antiscam.scam.mrbeast_lure", suffix=suffix)

        if GENERIC_PHISH_LURE.search(norm.compact) and (has_delivery or is_forwarded):
            return t(lang, "antiscam.scam.phish_lure", suffix=suffix)
    return None


def message_fingerprint(message: discord.Message) -> str | None:
    parts: list[discord.Message | discord.MessageSnapshot] = [
        message,
        *message.message_snapshots,
    ]
    chunks: list[str] = []
    has_media = False
    for part in parts:
        if part.attachments or part.embeds:
            has_media = True
        chunks.extend(_extract_part_texts(part))
    if not chunks:
        return None
    norm = normalize_text(" ".join(chunks))
    cleaned = MENTION_TAG.sub("", norm.folded)
    cleaned = WHITESPACE.sub(" ", cleaned).strip()
    cleaned = TRAILING_NOISE.sub("", cleaned).strip()
    if len(cleaned) < 4 and not has_media and not message.message_snapshots:
        return None
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:24]


def _honeypot_overwrites(
    channel: discord.TextChannel, guild: discord.Guild, config: GuildConfig
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    overwrites = {
        target: discord.PermissionOverwrite.from_pair(*overwrite.pair())
        for target, overwrite in channel.overwrites.items()
    }
    overwrites.setdefault(guild.default_role, discord.PermissionOverwrite()).update(
        view_channel=True, send_messages=True
    )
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
    return overwrites


class AppealModal(MoonModal):
    def __init__(
        self, cog: Antiscam, guild: discord.Guild, button: IncidentButton, lang: str
    ) -> None:
        super().__init__(title=t(lang, "antiscam.appeal_modal_title"), timeout=300)
        self.cog, self.guild, self.button, self.lang = cog, guild, button, lang
        self.verification: discord.ui.TextInput = discord.ui.TextInput(max_length=12)
        self.statement: discord.ui.TextInput = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            min_length=5,
            max_length=800,
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "antiscam.appeal_verify_label"),
                component=self.verification,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=t(lang, "antiscam.appeal_statement_label"),
                component=self.statement,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await acknowledge(interaction, True)
        if self.verification.value.strip().upper() != "APPEAL":
            raise Problem.from_key("antiscam.appeal_err_confirm")
        async with self.cog.bot.locks.for_key(
            ("appeal", self.guild.id, interaction.user.id)
        ):
            appeal = await self.cog.pending(self.guild, interaction, self.button)
            config = await self.cog.bot.db.config(self.guild.id)
            lang = config.language
            body = t(
                lang,
                "antiscam.appeal_log_body",
                user_id=appeal.id,
                incident=appeal.incident,
                statement=self.statement.value,
            )
            title = t(lang, "antiscam.appeal_log_title")
            delivered = False
            for channel in dict.fromkeys((config.alerts, config.logs)):
                if await log_event(
                    self.guild, channel, title, body, Tone.WARN, lang=lang
                ):
                    delivered = True
                    break
            if not delivered:
                owner = await resolve_member(self.guild, self.guild.owner_id)
                owner_body = (
                    f"📩 **Dạ papa ơi, có đơn kháng nghị mới cần papa xem giúp con ạ!**\n\n{body}"
                    if owner is not None and is_bot_owner_id(owner.id, bot=self.cog.bot)
                    else body
                )
                owner_view = ComponentV2Factory.build_card(
                    title=title,
                    emoji="📩",
                    sections=[owner_body],
                    thumbnail_url=guild_icon_url(self.guild),
                    accent_color=V2Palette.WARNING,
                    brand=self.guild.name,
                    lang=lang,
                )
                await api(
                    "Gửi kháng nghị tới chủ server",
                    owner.send(view=owner_view),
                )
            appeal.submitted = True
            await self.cog.bot.db.save(appeal)
        await respond(
            interaction,
            t(lang, "antiscam.appeal_submitted_title"),
            t(lang, "antiscam.appeal_submitted_body"),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )


class Antiscam(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._spam_history: dict[
            tuple[int, int], deque[tuple[float, int, str, discord.Message]]
        ] = {}
        self._spam_cleanup_at = 0.0
        self._invite_cache: OrderedDict[str, tuple[float, bool]] = OrderedDict()
        self._invite_lookup = asyncio.Semaphore(2)
        self._impersonation_seen: dict[tuple[int, int], float] = {}

    async def ensure_trap(
        self,
        guild: discord.Guild,
        *,
        selected: int = 0,
        create: bool = False,
        restore_name: bool = False,
        restore_position: bool = False,
    ) -> discord.TextChannel | None:
        async with self.bot.locks.for_key(("trap", guild.id)):
            config = await self.bot.db.config(guild.id)
            lang = config.language
            key = selected or config.trap
            if not key and not create:
                return None
            channel: discord.abc.GuildChannel | discord.Thread | None = (
                guild.get_channel(key)
            )
            if key and channel is None:
                try:
                    channel = await api("Tìm kênh Honeypot", guild.fetch_channel(key))
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound) or selected:
                        raise
            if channel is not None and not isinstance(channel, discord.TextChannel):
                raise Problem.from_key("antiscam.err.text_channel")
            if channel is None:
                channel = await api(
                    "Tạo kênh Honeypot",
                    guild.create_text_channel(
                        TRAP_CHANNEL_NAME,
                        position=0,
                        reason="Kênh bẫy chống scam Moonys",
                    ),
                )
                await self.bot.db.configure(guild.id, trap=channel.id, trap_warning=0)
                await api(
                    "Đặt vị trí kênh Honeypot",
                    channel.move(beginning=True, reason="Kênh bẫy chống scam Moonys"),
                )
            if selected and selected != config.trap:
                await self.bot.db.configure(guild.id, trap=channel.id, trap_warning=0)
            overwrites = _honeypot_overwrites(channel, guild, config)
            async with self.bot.locks.for_key(("panic", guild.id)):
                panic = await self.bot.db.find(LockdownSnapshot, guild.id)
                edit_kwargs: dict[str, Any] = {}
                if not panic and overwrites != channel.overwrites:
                    edit_kwargs["overwrites"] = overwrites
                if restore_name and channel.name != TRAP_CHANNEL_NAME:
                    edit_kwargs["name"] = TRAP_CHANNEL_NAME
                if edit_kwargs:
                    await api(
                        "Cấu hình kênh Honeypot",
                        channel.edit(
                            reason="Kênh bẫy chống scam Moonys", **edit_kwargs
                        ),
                    )
            if restore_position and channel.position != 0:
                await attempt(
                    "Khôi phục vị trí kênh Honeypot",
                    channel.move(beginning=True, reason="Kênh bẫy chống scam Moonys"),
                )
            warning = config.trap_warning if channel.id == config.trap else 0
            if warning:
                try:
                    await api(
                        "Kiểm tra cảnh báo Honeypot", channel.fetch_message(warning)
                    )
                    return channel
                except Problem as exc:
                    if not isinstance(exc.__cause__, discord.NotFound):
                        raise
            trap_view = ComponentV2Factory.build_card(
                title=t(lang, "antiscam.warning_title"),
                sections=[t(lang, "antiscam.warning_body")],
                thumbnail_url=guild_icon_url(guild),
                accent_color=V2Palette.DANGER,
                brand=guild.name,
                lang=lang,
            )
            message = await api(
                "Đăng cảnh báo Honeypot",
                channel.send(view=trap_view),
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

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        if not isinstance(after, discord.TextChannel):
            return
        guild = after.guild
        config = await self.bot.db.config(guild.id)
        if config.trap != after.id:
            return
        if await self.bot.db.find(LockdownSnapshot, guild.id):
            return
        name_tampered = (
            before.name == TRAP_CHANNEL_NAME and after.name != TRAP_CHANNEL_NAME
        )
        pos_tampered = before.position == 0 and after.position != 0
        perms_tampered = _honeypot_overwrites(after, guild, config) != after.overwrites
        if not (name_tampered or pos_tampered or perms_tampered):
            return
        lang = config.language
        try:
            await self.ensure_trap(
                guild,
                restore_name=name_tampered,
                restore_position=pos_tampered,
            )
            details = [
                t(lang, key)
                for flag, key in (
                    (name_tampered, "antiscam.detail.name"),
                    (pos_tampered, "antiscam.detail.position"),
                    (perms_tampered, "antiscam.detail.permissions"),
                )
                if flag
            ]
            await log_event(
                guild,
                config.logs,
                t(lang, "antiscam.restored_title"),
                t(
                    lang,
                    "antiscam.restored_body",
                    channel_id=after.id,
                    details=", ".join(details),
                ),
                Tone.WARN,
                lang=lang,
            )
        except Problem as exc:
            log.warning("Honeypot heal on update in %s: %s", guild.id, exc)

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

    async def _timeout_with_appeal(
        self,
        guild: discord.Guild,
        member: discord.Member,
        config: GuildConfig,
        incident_id: int,
        title_ok: str,
        title_fail: str,
        evidence: str,
        dm_intro: str,
        reason: str,
    ) -> None:
        lang = config.language
        until = discord.utils.utcnow() + timedelta(hours=24)
        ok = await attempt(
            "Timeout tài khoản", member.timeout(until, reason=reason[:512])
        )
        await log_event(
            guild,
            config.logs,
            title_ok if ok else title_fail,
            evidence,
            Tone.WARN,
            lang=lang,
        )
        if ok:
            async with self.bot.locks.for_key(("appeal", guild.id, member.id)):
                await self.bot.db.save(
                    Appeal(
                        guild.id,
                        member.id,
                        incident=incident_id,
                        expires=int(until.timestamp()),
                    )
                )
            appeal_view = incident_v2_view(
                t(lang, "antiscam.timeout_dm_title"),
                t(
                    lang,
                    "antiscam.timeout_dm_footer",
                    intro=dm_intro,
                    until=int(until.timestamp()),
                ),
                guild.id,
                member.id,
                incident_id,
                "appeal",
                emoji="⏳",
                thumbnail_url=guild_icon_url(guild),
                accent_color=V2Palette.WARNING,
                brand=guild.name,
                lang=lang,
            )
            await attempt(
                "Gửi DM kháng nghị timeout",
                member.send(view=appeal_view),
            )

    async def _contain_member(
        self,
        guild: discord.Guild,
        member: discord.Member,
        config: GuildConfig,
        incident_id: int,
        title: str,
        evidence: str,
        reason: str,
    ) -> None:
        lang = config.language
        if config.room and config.quarantine_role:
            try:
                await self.bot.cog(Quarantine).open_case(member, reason[:900])
                await log_event(
                    guild, config.logs, title, evidence, Tone.DANGER, lang=lang
                )
                if config.alerts and config.alerts != config.logs:
                    await log_event(
                        guild, config.alerts, title, evidence, Tone.DANGER, lang=lang
                    )
                return
            except Problem as exc:
                evidence = f"{evidence}\n{exc.render(lang)}"
        await self._timeout_with_appeal(
            guild,
            member,
            config,
            incident_id,
            title,
            title,
            evidence,
            t(lang, "antiscam.timeout_dm_scam", guild=guild.name, reason=reason),
            reason,
        )

    def _track_cross_channel_spam(
        self, guild_id: int, member_id: int, message: discord.Message
    ) -> list[discord.Message]:
        digest = message_fingerprint(message)
        if digest is None:
            return []
        now = monotonic()
        if now >= self._spam_cleanup_at:
            self._spam_history = {
                k: dq
                for k, dq in self._spam_history.items()
                if dq and dq[-1][0] >= now - SPAM_WINDOW
            }
            self._spam_cleanup_at = now + 60
        key = (guild_id, member_id)
        dq = self._spam_history.setdefault(key, deque(maxlen=20))
        while dq and dq[0][0] < now - SPAM_WINDOW:
            dq.popleft()
        dq.append((now, message.channel.id, digest, message))
        matching = [item for item in dq if item[2] == digest]
        channels = {item[1] for item in matching}
        if len(channels) >= SPAM_MIN_CHANNELS:
            self._spam_history.pop(key, None)
            return [item[3] for item in matching]
        return []

    async def unauthorized_invite(self, message: discord.Message) -> bool:
        guild = message.guild
        if guild is None:
            return False
        # Only Discord invite metadata is requested. Links to other hosts are never visited.
        parts: tuple[discord.Message | discord.MessageSnapshot, ...] = (
            message,
            *message.message_snapshots,
        )
        codes = dict.fromkeys(
            code for part in parts for code in DISCORD_INVITES.findall(part.content)
        )
        if len(codes) > 3:
            return True
        for code in codes:
            if code == guild.vanity_url_code:
                continue
            now = monotonic()
            cached = self._invite_cache.get(code)
            if cached is not None and cached[0] > now:
                if not cached[1]:
                    return True
                continue
            try:
                async with asyncio.timeout(3):
                    async with self._invite_lookup:
                        invite = await self.bot.fetch_invite(
                            code, with_counts=False, with_expiration=False
                        )
                allowed = invite.guild is not None and invite.guild.id == guild.id
            except discord.NotFound:
                allowed = False
            except (discord.HTTPException, discord.RateLimited, TimeoutError):
                continue
            self._invite_cache[code] = (now + 60, allowed)
            self._invite_cache.move_to_end(code)
            if len(self._invite_cache) > 512:
                self._invite_cache.popitem(last=False)
            if not allowed:
                return True
        return False

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        member, guild = message.author, message.guild
        if (
            not guild
            or not is_allowed_guild(guild.id)
            or member.id in system_bot_ids(self.bot, guild)
        ):
            return
        config = await self.bot.db.config(guild.id)
        if not config.anti_scam_enabled:
            return
        lang = config.language

        if message.channel.id == config.trap:
            if message.webhook_id:
                await attempt("Xóa tin webhook trong kênh bẫy", message.delete())
                await log_event(
                    guild,
                    config.logs,
                    t(lang, "antiscam.webhook_trap_title"),
                    t(
                        lang,
                        "antiscam.webhook_trap_body",
                        webhook_id=message.webhook_id,
                        message_id=message.id,
                    ),
                    Tone.WARN,
                    lang=lang,
                )
                return
            if (
                not isinstance(member, discord.Member)
                or member.bot
                or staff(member, config)
                or is_trusted_system_actor(self.bot, guild, member.id, config)
            ):
                return
            await attempt("Xóa tin trong kênh bẫy", message.delete())
            evidence = f"{member.mention} • <#{config.trap}> • `{message.id}`"
            if suspicious(message):
                await self._contain_member(
                    guild,
                    member,
                    config,
                    message.id,
                    t(lang, "antiscam.server_scam_title"),
                    evidence,
                    f"Tin rủi ro cao trong kênh bẫy {message.id}",
                )
                return
            await self._timeout_with_appeal(
                guild,
                member,
                config,
                message.id,
                t(lang, "antiscam.trap_timeout_title"),
                t(lang, "antiscam.trap_timeout_failed"),
                evidence,
                t(lang, "antiscam.timeout_dm_trap", guild=guild.name),
                f"Nhắn tin trong kênh bẫy {message.id}",
            )
            return

        if message.webhook_id:
            reason = server_scam_reason(message, lang=lang)
            if reason:
                await attempt("Xóa tin scam từ webhook", message.delete())
                await log_event(
                    guild,
                    config.logs,
                    t(lang, "antiscam.webhook_scam_title"),
                    t(
                        lang,
                        "antiscam.webhook_scam_body",
                        webhook_id=message.webhook_id,
                        channel_id=message.channel.id,
                        reason=reason,
                    ),
                    Tone.DANGER,
                    lang=lang,
                )
            return

        if (
            not isinstance(member, discord.Member)
            or member.bot
            or staff(member, config)
            or is_trusted_system_actor(self.bot, guild, member, config)
        ):
            return

        scam = server_scam_reason(message, lang=lang)
        if scam is None and (
            message.mention_everyone
            or len(EVERYONE_MENTION.findall(message.content)) >= 3
        ):
            scam = t(lang, "guard.scam.mass_mention")
        if scam is None and await self.unauthorized_invite(message):
            scam = t(lang, "guard.scam.invite")
        if scam:
            await attempt("Xóa tin scam", message.delete())
            evidence = t(
                lang,
                "antiscam.server_scam_body",
                member=member.mention,
                channel_id=message.channel.id,
                message_id=message.id,
                reason=scam,
            )
            await self._contain_member(
                guild,
                member,
                config,
                message.id,
                t(lang, "antiscam.server_scam_title"),
                evidence,
                f"Chống scam: {scam}",
            )
            return

        spam_messages = self._track_cross_channel_spam(guild.id, member.id, message)
        if spam_messages:
            channel_mentions = ", ".join(
                f"<#{cid}>"
                for cid in dict.fromkeys(m.channel.id for m in spam_messages)
            )
            for spam_msg in spam_messages:
                await attempt("Xóa tin spam đa kênh", spam_msg.delete())
            evidence = t(
                lang,
                "antiscam.spam_body",
                member=member.mention,
                count=len({m.channel.id for m in spam_messages}),
                window=int(SPAM_WINDOW),
                channels=channel_mentions,
            )
            await self._contain_member(
                guild,
                member,
                config,
                message.id,
                t(lang, "antiscam.spam_detected_title"),
                evidence,
                t(lang, "antiscam.spam_reason", channels=channel_mentions),
            )

    async def check_impersonation(self, member: discord.Member) -> bool:
        guild = member.guild
        if not is_allowed_guild(guild.id) or member.bot:
            return False
        config = await self.bot.db.config(guild.id)
        lang = config.language
        if (
            not config.anti_scam_enabled
            or staff(member, config)
            or is_trusted_system_actor(self.bot, guild, member, config)
        ):
            return False
        candidate_names = {
            canonical_name(n)
            for n in (
                member.display_name,
                member.name,
                getattr(member, "global_name", None),
            )
            if n
        }
        candidate_names.discard("")
        if not candidate_names:
            return False

        owner_ids = trusted_owner_ids(self.bot, guild)
        matched_vip: discord.Member | None = None
        for vip in guild.members:
            if vip.bot or vip.id == member.id:
                continue
            if vip.id not in owner_ids and not vip.guild_permissions.administrator:
                continue
            vip_names = {
                canonical_name(n)
                for n in (
                    vip.display_name,
                    vip.name,
                    getattr(vip, "global_name", None),
                )
                if n
            }
            if any(len(vn) >= 3 and vn in candidate_names for vn in vip_names):
                matched_vip = vip
                break

        if matched_vip is None:
            return False

        now = monotonic()
        self._impersonation_seen = {
            k: v
            for k, v in self._impersonation_seen.items()
            if now - v < IMPERSONATION_COOLDOWN
        }
        cache_key = (guild.id, member.id)
        if cache_key in self._impersonation_seen:
            return True
        self._impersonation_seen[cache_key] = now

        role_label = t(
            lang,
            "antiscam.role_owner"
            if matched_vip.id in owner_ids
            else "antiscam.role_admin",
        )
        reason = t(
            lang,
            "antiscam.impersonation_reason",
            role=role_label,
            vip_name=matched_vip.display_name,
            vip_id=matched_vip.id,
            display_name=member.display_name,
        )
        evidence = t(
            lang,
            "antiscam.impersonation_body",
            member=member.mention,
            member_id=member.id,
            role=role_label,
            vip=matched_vip.mention,
            display_name=member.display_name,
        )
        title = t(lang, "antiscam.impersonation_title")
        await log_event(guild, config.logs, title, evidence, Tone.DANGER, lang=lang)
        if config.alerts and config.alerts != config.logs:
            await log_event(guild, config.alerts, title, evidence, Tone.WARN, lang=lang)
        if config.room and config.quarantine_role:
            try:
                await self.bot.cog(Quarantine).open_case(member, reason)
            except Problem as exc:
                await log_event(
                    guild,
                    config.logs,
                    t(lang, "antiscam.impersonation_quarantine_failed"),
                    f"{evidence}\n{exc.render(lang)}",
                    Tone.WARN,
                    lang=lang,
                )
        return True

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self.check_impersonation(member)

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if before.display_name != after.display_name or before.name != after.name:
            await self.check_impersonation(after)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        if before.display_name == after.display_name and before.name == after.name:
            return
        for guild in self.bot.guilds:
            member = guild.get_member(after.id)
            if member is not None:
                await self.check_impersonation(member)

    async def pending(
        self,
        guild: discord.Guild,
        interaction: discord.Interaction,
        button: IncidentButton,
    ) -> Appeal:
        if interaction.user.id != button.subject:
            raise Problem.from_key("antiscam.appeal_err_owner")
        appeal = await self.bot.db.find(Appeal, guild.id, button.subject)
        if (
            not appeal
            or appeal.incident != button.incident
            or appeal.expires <= time.time()
            or appeal.submitted
        ):
            raise Problem.from_key("antiscam.appeal_err_expired")
        return appeal

    async def handle_button(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        button: IncidentButton,
    ) -> None:
        await self.pending(guild, interaction, button)
        config = await self.bot.db.config(guild.id)
        await api(
            "Mở biểu mẫu kháng nghị",
            interaction.response.send_modal(
                AppealModal(self, guild, button, config.language)
            ),
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Antiscam(bot))
