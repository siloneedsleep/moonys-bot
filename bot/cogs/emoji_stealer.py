from __future__ import annotations

import asyncio
import io
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from bot.utils.checks import (
    MoonCog,
    check_guild_owner,
    guild_of,
    hybrid,
    member_of,
)
from bot.utils.discord_io import Problem, acknowledge, api, respond
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)

EMOJI_MAX_BYTES = 256 * 1024
STICKER_MAX_BYTES = 512 * 1024
MAX_BATCH_EMOJIS = 10
BATCH_STEAL_DELAY_SECONDS = 0.35
DOWNLOAD_CHUNK_SIZE = 16 * 1024

CUSTOM_EMOJI_RE = re.compile(
    r"<(?P<animated>a?):(?P<name>[a-zA-Z0-9_]{2,32}):(?P<id>\d{17,22})>"
)
_NON_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")


@dataclass(frozen=True, slots=True)
class ParsedEmoji:
    animated: bool
    name: str
    emoji_id: int

    @property
    def url(self) -> str:
        ext = "gif" if self.animated else "png"
        return f"https://cdn.discordapp.com/emojis/{self.emoji_id}.{ext}"


def sanitize_emoji_name(raw: str | None, fallback: str = "moonys_emoji") -> str:
    if not raw:
        return fallback
    cleaned = _NON_IDENT_RE.sub("_", raw.strip())
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("_")[:32]
    return cleaned if len(cleaned) >= 2 else fallback


def sanitize_sticker_name(raw: str | None, fallback: str = "moonys_sticker") -> str:
    if not raw:
        return fallback
    cleaned = _NON_IDENT_RE.sub("_", raw.strip())
    cleaned = _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("_")[:30]
    return cleaned if len(cleaned) >= 2 else fallback


def parse_custom_emojis(text: str | None) -> list[ParsedEmoji]:
    if not text:
        return []
    seen: set[int] = set()
    items: list[ParsedEmoji] = []
    for match in CUSTOM_EMOJI_RE.finditer(text):
        emoji_id = int(match.group("id"))
        if emoji_id in seen:
            continue
        seen.add(emoji_id)
        items.append(
            ParsedEmoji(
                animated=bool(match.group("animated")),
                name=match.group("name"),
                emoji_id=emoji_id,
            )
        )
    return items


def is_http_url(text: str | None) -> bool:
    if not text:
        return False
    cleaned = text.strip()
    if " " in cleaned or "\n" in cleaned:
        return False
    parsed = urlsplit(cleaned)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def detect_image_format(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def emoji_slot_counts(guild: discord.Guild) -> tuple[int, int, int]:
    static_used = sum(1 for item in guild.emojis if not item.animated)
    animated_used = sum(1 for item in guild.emojis if item.animated)
    return static_used, animated_used, guild.emoji_limit


async def download_bounded_asset(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_bytes: int,
) -> tuple[bytes, str]:
    if not is_http_url(url):
        raise Problem.from_key("steal.err.invalid_url")
    limit_kb = max_bytes // 1024
    try:
        async with session.get(url.strip()) as response:
            if response.status != 200:
                raise Problem.from_key(
                    "steal.err.download_failed", status=response.status
                )
            content_length = response.headers.get("Content-Length")
            if (
                content_length
                and content_length.isdigit()
                and int(content_length) > max_bytes
            ):
                raise Problem.from_key("steal.err.file_too_large", limit_kb=limit_kb)
            buffer = bytearray()
            async for chunk in response.content.iter_chunked(DOWNLOAD_CHUNK_SIZE):
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise Problem.from_key(
                        "steal.err.file_too_large", limit_kb=limit_kb
                    )
    except Problem:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise Problem.from_key("steal.err.download_network") from exc

    raw = bytes(buffer)
    fmt = detect_image_format(raw)
    if fmt is None:
        raise Problem.from_key("steal.err.invalid_image")
    return raw, fmt


async def read_bounded_attachment(
    attachment: discord.Attachment, *, max_bytes: int
) -> tuple[bytes, str]:
    limit_kb = max_bytes // 1024
    if attachment.size > max_bytes:
        raise Problem.from_key("steal.err.file_too_large", limit_kb=limit_kb)
    try:
        raw = await attachment.read()
    except (discord.HTTPException, discord.NotFound) as exc:
        raise Problem.from_key("steal.err.download_network") from exc
    if len(raw) > max_bytes:
        raise Problem.from_key("steal.err.file_too_large", limit_kb=limit_kb)
    fmt = detect_image_format(raw)
    if fmt is None:
        raise Problem.from_key("steal.err.invalid_image")
    return raw, fmt


def _first_image_attachment(
    attachments: list[discord.Attachment],
) -> discord.Attachment | None:
    for item in attachments:
        content_type = (item.content_type or "").lower()
        suffix = Path(item.filename).suffix.lower()
        if content_type.startswith("image/") or suffix in (
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".gif",
            ".apng",
        ):
            return item
    return attachments[0] if attachments else None


class EmojiStealer(MoonCog):
    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._session: aiohttp.ClientSession | None = None

    async def cog_unload(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _http_session(self) -> aiohttp.ClientSession:
        shared = getattr(self.bot, "http_session", None)
        if isinstance(shared, aiohttp.ClientSession) and not shared.closed:
            return shared
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
        return self._session

    async def _ensure_permissions(
        self, guild: discord.Guild, author: discord.Member
    ) -> None:
        is_owner = await check_guild_owner(self.bot, guild, author)
        if not (
            is_owner
            or author.guild_permissions.administrator
            or author.guild_permissions.manage_emojis_and_stickers
        ):
            raise Problem.from_key("steal.err.user_permission")
        me = guild.me
        if me is None or not me.guild_permissions.manage_emojis_and_stickers:
            raise Problem.from_key("steal.err.bot_permission")

    async def _fetch_referenced_message(
        self, ctx: commands.Context[Any]
    ) -> discord.Message | None:
        message = getattr(ctx, "message", None)
        ref = getattr(message, "reference", None) if message is not None else None
        if ref is None:
            return None
        if isinstance(ref.resolved, discord.Message):
            return ref.resolved
        if ref.message_id and hasattr(ctx.channel, "fetch_message"):
            try:
                return await ctx.channel.fetch_message(ref.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return None

    async def _steal_stickers_from_source(
        self,
        ctx: commands.Context[Any],
        guild: discord.Guild,
        author: discord.Member,
        *,
        stickers: list[discord.StickerItem],
        image: discord.Attachment | None,
        name: str | None,
        emoji: str,
        lang: str,
    ) -> None:
        tag_emoji = (emoji or "✨").strip()[:200] or "✨"
        created_stickers: list[discord.GuildSticker] = []
        skipped_lottie: list[str] = []
        failed_notes: list[str] = []
        used_before = len(guild.stickers)
        limit = guild.sticker_limit

        if stickers:
            if all(
                item.format == discord.StickerFormatType.lottie for item in stickers
            ):
                await respond(
                    ctx,
                    t(lang, "steal.sticker.lottie_title"),
                    t(lang, "steal.sticker.lottie_body"),
                    Tone.WARN,
                    lang=lang,
                )
                return

            session = await self._http_session()
            for item in stickers:
                if item.format == discord.StickerFormatType.lottie:
                    skipped_lottie.append(item.name)
                    continue
                if used_before + len(created_stickers) >= limit:
                    if not created_stickers:
                        raise Problem.from_key(
                            "steal.err.sticker_slots_full",
                            used=used_before,
                            limit=limit,
                        )
                    failed_notes.append(
                        t(
                            lang,
                            "steal.sticker.slot_full_note",
                            name=item.name,
                            limit=limit,
                        )
                    )
                    break

                raw_bytes, fmt = await download_bounded_asset(
                    session, item.url, max_bytes=STICKER_MAX_BYTES
                )
                clean_name = sanitize_sticker_name(
                    name if len(stickers) == 1 and name else item.name,
                    fallback="moonys_sticker",
                )
                ext = "gif" if fmt == "gif" else "png"
                try:
                    created = await guild.create_sticker(
                        name=clean_name,
                        description=f"Stolen by {author.display_name}"[:100],
                        emoji=tag_emoji,
                        file=discord.File(
                            io.BytesIO(raw_bytes), filename=f"{clean_name}.{ext}"
                        ),
                        reason=f"Steal sticker bởi {author}",
                    )
                    created_stickers.append(created)
                except discord.Forbidden as exc:
                    raise Problem.from_key("steal.err.bot_permission") from exc
                except discord.HTTPException as exc:
                    detail = exc.text or str(exc)
                    if len(stickers) == 1 and not created_stickers:
                        raise Problem.from_key(
                            "steal.err.discord_failed", detail=detail
                        ) from exc
                    failed_notes.append(f"`{clean_name}`: {detail}")
        elif image is not None:
            if used_before >= limit:
                raise Problem.from_key(
                    "steal.err.sticker_slots_full",
                    used=used_before,
                    limit=limit,
                )
            raw_bytes, fmt = await read_bounded_attachment(
                image, max_bytes=STICKER_MAX_BYTES
            )
            default_name = Path(image.filename).stem
            clean_name = sanitize_sticker_name(
                name or default_name, fallback="moonys_sticker"
            )
            ext = "gif" if fmt == "gif" else "png"
            try:
                created = await guild.create_sticker(
                    name=clean_name,
                    description=f"Stolen by {author.display_name}"[:100],
                    emoji=tag_emoji,
                    file=discord.File(
                        io.BytesIO(raw_bytes), filename=f"{clean_name}.{ext}"
                    ),
                    reason=f"Steal sticker bởi {author}",
                )
                created_stickers.append(created)
            except discord.Forbidden as exc:
                raise Problem.from_key("steal.err.bot_permission") from exc
            except discord.HTTPException as exc:
                raise Problem.from_key(
                    "steal.err.discord_failed", detail=exc.text or str(exc)
                ) from exc

        if not created_stickers:
            raise Problem.from_key("steal.err.no_sticker_created")

        cached_ids = {s.id for s in guild.stickers}
        new_uncached = sum(1 for s in created_stickers if s.id not in cached_ids)
        used_after = min(limit, len(guild.stickers) + new_uncached)
        remaining = max(0, limit - used_after)

        lines = [
            t(
                lang,
                "steal.sticker.item_line",
                name=st.name,
                sticker_id=st.id,
                emoji=tag_emoji,
            )
            for st in created_stickers
        ]
        if skipped_lottie:
            lines.append(
                t(
                    lang,
                    "steal.sticker.skipped_lottie",
                    names=", ".join(f"`{n}`" for n in skipped_lottie),
                )
            )
        if failed_notes:
            lines.append("\n".join(f"• ⚠️ {note}" for note in failed_notes))

        embed = EmbedFactory.build(
            t(lang, "steal.sticker.success_title", count=len(created_stickers)),
            t(
                lang,
                "steal.sticker.success_body",
                items="\n".join(lines),
                used=used_after,
                limit=limit,
                remaining=remaining,
            ),
            Tone.SUCCESS,
            lang=lang,
        )
        embed.set_image(url=created_stickers[0].url)
        await api("Gửi kết quả steal sticker", ctx.send(embed=embed))

    async def _create_emojis(
        self,
        ctx: commands.Context[Any],
        guild: discord.Guild,
        author: discord.Member,
        *,
        jobs: list[tuple[str, bytes, bool]],
        truncated_count: int,
        pre_failed: list[str],
        lang: str,
    ) -> None:
        static_used, animated_used, limit = emoji_slot_counts(guild)
        added_static = 0
        added_animated = 0
        created: list[discord.Emoji] = []
        notes: list[str] = list(pre_failed)

        for index, (clean_name, raw_bytes, is_animated) in enumerate(jobs):
            cur_used = (
                animated_used + added_animated
                if is_animated
                else static_used + added_static
            )
            if cur_used >= limit:
                kind = t(
                    lang,
                    "steal.kind.animated" if is_animated else "steal.kind.static",
                )
                if not created and len(jobs) == 1:
                    raise Problem.from_key(
                        "steal.err.emoji_slots_full",
                        kind=kind,
                        used=cur_used,
                        limit=limit,
                    )
                notes.append(
                    t(
                        lang,
                        "steal.emoji.slot_full_note",
                        name=clean_name,
                        kind=kind,
                        limit=limit,
                    )
                )
                continue

            if index > 0:
                await asyncio.sleep(BATCH_STEAL_DELAY_SECONDS)

            try:
                new_emoji = await guild.create_custom_emoji(
                    name=clean_name,
                    image=raw_bytes,
                    reason=f"Steal bởi {author}",
                )
            except discord.Forbidden as exc:
                raise Problem.from_key("steal.err.bot_permission") from exc
            except discord.HTTPException as exc:
                detail = exc.text or str(exc)
                if len(jobs) == 1 and not created:
                    raise Problem.from_key(
                        "steal.err.discord_failed", detail=detail
                    ) from exc
                notes.append(f"`{clean_name}`: {detail}")
                continue

            created.append(new_emoji)
            if new_emoji.animated or is_animated:
                added_animated += 1
            else:
                added_static += 1

        if not created:
            if notes:
                await respond(
                    ctx,
                    t(lang, "steal.emoji.none_title"),
                    "\n".join(f"• {note}" for note in notes),
                    Tone.WARN,
                    lang=lang,
                )
                return
            raise Problem.from_key("steal.err.no_emoji_found")

        if truncated_count > 0:
            notes.append(
                t(
                    lang,
                    "steal.emoji.batch_capped",
                    max_batch=MAX_BATCH_EMOJIS,
                    skipped=truncated_count,
                )
            )

        static_total = min(limit, static_used + added_static)
        animated_total = min(limit, animated_used + added_animated)
        static_rem = max(0, limit - static_total)
        animated_rem = max(0, limit - animated_total)

        item_lines = [
            t(
                lang,
                "steal.emoji.item_line",
                rendered=str(item),
                name=item.name,
                emoji_id=item.id,
            )
            for item in created
        ]
        notes_block = (
            "\n\n" + "\n".join(f"• ⚠️ {note}" for note in notes) if notes else ""
        )
        embed = EmbedFactory.build(
            t(lang, "steal.emoji.success_title", count=len(created)),
            t(
                lang,
                "steal.emoji.success_body",
                items="\n".join(item_lines),
                static_used=static_total,
                static_rem=static_rem,
                animated_used=animated_total,
                animated_rem=animated_rem,
                limit=limit,
                notes=notes_block,
            ),
            Tone.SUCCESS,
            lang=lang,
        )
        embed.set_thumbnail(url=created[0].url)
        await api("Gửi kết quả steal emoji", ctx.send(embed=embed))

    @hybrid(name="steal", aliases=["cuopemoji", "addemoji", "stealemoji"])
    @app_commands.default_permissions(manage_emojis_and_stickers=True)
    @app_commands.describe(
        emojis="Custom emoji (<:ten:id>, hỗ trợ tối đa 10) hoặc link ảnh/GIF",
        name="Tên tùy chỉnh (chỉ dùng khi steal 1 emoji, link ảnh hoặc tệp)",
        image="Ảnh/GIF tải lên trực tiếp (PNG, JPG, WEBP, GIF ≤ 256 KB)",
    )
    async def steal(
        self,
        ctx: commands.Context[Any],
        emojis: str | None = None,
        name: str | None = None,
        image: discord.Attachment | None = None,
    ) -> None:
        """Steal custom emoji (tối đa 10), ảnh/GIF hoặc reply tin nhắn vào server."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        await self._ensure_permissions(guild, author)

        msg = getattr(ctx, "message", None)
        attachment = image
        if attachment is None and ctx.interaction is None and msg is not None:
            attachment = _first_image_attachment(list(msg.attachments))

        combined_text = " ".join(part for part in (emojis, name) if part)
        if ctx.interaction is None and msg is not None:
            msg_content = getattr(msg, "content", "") or ""
            if len(parse_custom_emojis(msg_content)) > len(
                parse_custom_emojis(combined_text)
            ):
                combined_text = msg_content

        parsed_emojis = parse_custom_emojis(combined_text)
        url_input = (
            emojis.strip()
            if emojis is not None
            and not parsed_emojis
            and attachment is None
            and is_http_url(emojis)
            else None
        )

        custom_name = name
        if custom_name is None and emojis and not parsed_emojis and url_input is None:
            custom_name = emojis

        has_direct_input = bool(parsed_emojis or url_input or attachment is not None)
        ref_msg = (
            None if has_direct_input else await self._fetch_referenced_message(ctx)
        )

        if not has_direct_input and ref_msg is None:
            await respond(
                ctx,
                t(lang, "steal.guide.title"),
                t(lang, "steal.guide.body"),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        await acknowledge(ctx, private=False)

        if ref_msg is not None:
            if ref_msg.stickers:
                await self._steal_stickers_from_source(
                    ctx,
                    guild,
                    author,
                    stickers=list(ref_msg.stickers),
                    image=None,
                    name=custom_name,
                    emoji="✨",
                    lang=lang,
                )
                return
            parsed_emojis = parse_custom_emojis(ref_msg.content)
            if not parsed_emojis:
                ref_att = _first_image_attachment(list(ref_msg.attachments))
                if ref_att is not None:
                    attachment = ref_att
                else:
                    raise Problem.from_key("steal.err.reply_empty")

        jobs: list[tuple[str, bytes, bool]] = []
        pre_failed: list[str] = []
        truncated_count = 0

        if parsed_emojis:
            if len(parsed_emojis) > MAX_BATCH_EMOJIS:
                truncated_count = len(parsed_emojis) - MAX_BATCH_EMOJIS
                parsed_emojis = parsed_emojis[:MAX_BATCH_EMOJIS]

            static_used, animated_used, limit = emoji_slot_counts(guild)
            if all(not e.animated for e in parsed_emojis) and static_used >= limit:
                raise Problem.from_key(
                    "steal.err.emoji_slots_full",
                    kind=t(lang, "steal.kind.static"),
                    used=static_used,
                    limit=limit,
                )
            if all(e.animated for e in parsed_emojis) and animated_used >= limit:
                raise Problem.from_key(
                    "steal.err.emoji_slots_full",
                    kind=t(lang, "steal.kind.animated"),
                    used=animated_used,
                    limit=limit,
                )

            session = await self._http_session()
            for item in parsed_emojis:
                clean_name = sanitize_emoji_name(
                    custom_name
                    if len(parsed_emojis) == 1 and custom_name
                    else item.name,
                    fallback="moonys_emoji",
                )
                try:
                    raw_bytes, _ = await download_bounded_asset(
                        session, item.url, max_bytes=EMOJI_MAX_BYTES
                    )
                except Problem as exc:
                    if len(parsed_emojis) == 1:
                        raise
                    pre_failed.append(f"`{clean_name}`: {exc.render(lang)}")
                    continue
                jobs.append((clean_name, raw_bytes, item.animated))
        elif attachment is not None:
            raw_bytes, fmt = await read_bounded_attachment(
                attachment, max_bytes=EMOJI_MAX_BYTES
            )
            clean_name = sanitize_emoji_name(
                custom_name or Path(attachment.filename).stem,
                fallback="moonys_emoji",
            )
            jobs.append((clean_name, raw_bytes, fmt == "gif"))
        elif url_input is not None:
            session = await self._http_session()
            raw_bytes, fmt = await download_bounded_asset(
                session, url_input, max_bytes=EMOJI_MAX_BYTES
            )
            url_stem = Path(urlsplit(url_input).path).stem
            clean_name = sanitize_emoji_name(
                custom_name or url_stem,
                fallback="moonys_emoji",
            )
            jobs.append((clean_name, raw_bytes, fmt == "gif"))

        await self._create_emojis(
            ctx,
            guild,
            author,
            jobs=jobs,
            truncated_count=truncated_count,
            pre_failed=pre_failed,
            lang=lang,
        )

    @hybrid(
        name="steal-sticker",
        aliases=["stealsticker", "cuopsticker", "addsticker"],
    )
    @app_commands.default_permissions(manage_emojis_and_stickers=True)
    @app_commands.describe(
        name="Tên sticker tùy chỉnh (2 - 30 ký tự, mặc định giữ tên gốc)",
        emoji="Emoji Unicode đại diện cho sticker (mặc định ✨)",
        image="Ảnh PNG/APNG/GIF (≤ 512 KB) để tạo thành sticker server",
    )
    async def steal_sticker(
        self,
        ctx: commands.Context[Any],
        name: str | None = None,
        emoji: str = "✨",
        image: discord.Attachment | None = None,
    ) -> None:
        """Steal sticker (PNG/APNG/GIF) từ tin nhắn reply hoặc tệp ảnh tải lên."""
        guild = guild_of(ctx)
        author = member_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        await self._ensure_permissions(guild, author)

        msg = getattr(ctx, "message", None)
        attachment = image
        if attachment is None and ctx.interaction is None and msg is not None:
            attachment = _first_image_attachment(list(msg.attachments))

        ref_msg = (
            await self._fetch_referenced_message(ctx) if attachment is None else None
        )
        stickers = list(ref_msg.stickers) if ref_msg is not None else []
        if attachment is None and not stickers and ref_msg is not None:
            attachment = _first_image_attachment(list(ref_msg.attachments))

        if not stickers and attachment is None:
            await respond(
                ctx,
                t(lang, "steal.sticker.guide_title"),
                t(lang, "steal.sticker.guide_body"),
                Tone.BRAND,
                private=True,
                lang=lang,
            )
            return

        await acknowledge(ctx, private=False)
        await self._steal_stickers_from_source(
            ctx,
            guild,
            author,
            stickers=stickers,
            image=attachment,
            name=name,
            emoji=emoji,
            lang=lang,
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(EmojiStealer(bot))
