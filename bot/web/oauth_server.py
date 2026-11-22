from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
import ssl
from collections import OrderedDict
from dataclasses import dataclass, replace
from html import escape
from sqlite3 import Error as SQLiteError
from time import monotonic, time
from typing import TYPE_CHECKING
from urllib.parse import quote, urlencode

import aiohttp
import discord
from aiohttp import web
from nacl.exceptions import CryptoError
from nacl.secret import SecretBox
from pymongo.errors import PyMongoError

from bot.database.models import GuildConfig, VerifiedMemberToken
from bot.utils.discord_io import (
    Problem,
    add_roles_with_retry,
    api,
    attempt,
    log_event,
)
from bot.utils.embed_factory import Tone
from bot.utils.security_helpers import can_assign_security_member_role
from bot.web.discord_oauth import (
    DISCORD_AUTHORIZE,
    SCOPES,
    DiscordOAuth,
    OAuthError,
    OAuthTokens,
    RestoreStopped,
    check_stopped,
)

if TYPE_CHECKING:
    from bot.security_bot import MoonysSecurityBot

__all__ = ["OAuthError", "OAuthServer"]

log = logging.getLogger(__name__)
STATE_TTL = 600
MAX_PENDING_STATES = 4096
INSTANCE_CHECK_HEADER = "X-Moonys-Instance-Check"
RETRY_MESSAGE = "Hãy quay lại kênh xác minh trên Discord và lấy liên kết mới."


@dataclass(frozen=True, slots=True)
class _Verification:
    guild_id: int
    user_id: int
    destination_id: int | None
    prompt: str
    expires_at: float


def _page(
    title: str,
    message: str,
    status: int = 200,
    *,
    link: tuple[str, str] | None = None,
) -> web.Response:
    action = (
        f'<a href="{escape(link[1], quote=True)}">{escape(link[0])}</a>' if link else ""
    )
    color = "#92e6ba" if status == 200 else "#ffd297"
    return web.Response(
        text=f"""<!doctype html>
<html lang="vi">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escape(title)} · Moonys Security</title>
    <style>
      :root {{ color-scheme: dark }}
      body {{ margin:0; min-height:100vh; display:grid; place-items:center;
        padding:24px; box-sizing:border-box; font:1rem/1.55 system-ui,sans-serif;
        background:#101118; color:#f1f1fb }}
      main {{ max-width:34rem; padding:clamp(1.5rem,5vw,3rem); background:#1b1d2a;
        border:1px solid #373b51; border-radius:20px }}
      h1 {{ color:{color}; line-height:1.2; font-size:clamp(1.6rem,5vw,2.4rem) }}
      p {{ color:#c5c8da }}
      small {{ color:#c1b8ff; font-weight:700 }}
      a {{ display:inline-block; margin-top:8px; padding:10px 16px;
        background:#c1b8ff; color:#19162d; border-radius:10px; font-weight:650 }}
    </style>
  </head>
  <body><main><small>Moonys Security</small>
    <h1>{escape(title)}</h1><p>{escape(message)}</p>{action}
  </main></body>
</html>""",
        content_type="text/html",
        status=status,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            ),
        },
    )


class OAuthServer:
    def __init__(self, bot: MoonysSecurityBot) -> None:
        settings = bot.settings
        if not settings.security_client_id or not settings.security_client_secret:
            raise ValueError("Moonys Security cần thông tin OAuth2 của ứng dụng.")
        self.bot = bot
        self._client_id = settings.security_client_id
        self._client_secret = settings.security_client_secret
        secret = settings.security_client_secret.encode()
        self._state_key = hmac.digest(secret, b"Moonys security state key v1", "sha256")
        self._token_box = SecretBox(
            hmac.digest(secret, b"Moonys security token key v1", "sha256")
        )
        self._pending: OrderedDict[str, _Verification] = OrderedDict()
        self._instance_check = secrets.token_urlsafe(24)
        self._client: DiscordOAuth | None = None
        self.app = web.Application()
        self.app.router.add_get("/health", self._health)
        self.app.router.add_get("/callback", self.handle_callback, allow_head=False)

    @property
    def _discord(self) -> DiscordOAuth:
        if self._client is None:
            raise OAuthError(
                "Moonys Security đang khởi động. Hãy thử lại sau.", status=503
            )
        return self._client

    async def run(self) -> None:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15),
            headers={
                "User-Agent": "DiscordBot (https://github.com/siloneedsleep/moonys-bot, 1.0)"
            },
        ) as client:
            self._client = DiscordOAuth(client, self._client_id, self._client_secret)
            runner = web.AppRunner(self.app, access_log=None, shutdown_timeout=15)
            try:
                await runner.setup()
                settings = self.bot.settings
                tls = None
                if settings.security_tls_cert and settings.security_tls_key:
                    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    tls.load_cert_chain(
                        settings.security_tls_cert, settings.security_tls_key
                    )
                await web.TCPSite(
                    runner,
                    settings.security_web_host,
                    settings.security_web_port,
                    ssl_context=tls,
                ).start()
                log.info(
                    "Moonys Security OAuth2 đang lắng nghe ở cổng %s.",
                    settings.security_web_port,
                )
                await asyncio.Future()
            finally:
                await runner.cleanup()
                self._client = None
                self._pending.clear()

    async def _health(self, request: web.Request) -> web.Response:
        ready = self.bot.is_ready()
        headers = {"Cache-Control": "no-store"}
        if hmac.compare_digest(
            request.headers.get(INSTANCE_CHECK_HEADER, "").encode(),
            self._instance_check.encode(),
        ):
            headers[INSTANCE_CHECK_HEADER] = self._instance_check
        return web.json_response(
            {"ready": ready},
            status=200 if ready else 503,
            headers=headers,
        )

    async def public_ready(self) -> bool:
        health_url = (
            self.bot.settings.security_redirect_uri.removesuffix("/callback")
            + "/health"
        )
        try:
            async with (
                aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as session,
                session.get(
                    health_url,
                    allow_redirects=False,
                    headers={INSTANCE_CHECK_HEADER: self._instance_check},
                ) as response,
            ):
                return (
                    response.status == 200
                    and response.headers.get(INSTANCE_CHECK_HEADER)
                    == self._instance_check
                    and await response.json() == {"ready": True}
                )
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return False

    def _destination(self, source_id: int) -> discord.Guild | None:
        configured = self.bot.settings.security_restore_guild_id
        if configured is None or configured == source_id:
            return None
        destination = self.bot.get_guild(configured)
        return (
            destination
            if destination is not None and not destination.unavailable
            else None
        )

    def restore_consent_text(self, guild: discord.Guild) -> str:
        def label(server: discord.Guild) -> str:
            name = discord.utils.escape_mentions(
                discord.utils.escape_markdown(server.name)
            )
            return f"**{name}** (ID {server.id})"

        destination = self._destination(guild.id)
        servers = label(guild)
        if destination is not None:
            servers = (
                f"{servers} hoặc {label(destination)} nếu cộng đồng chuyển máy chủ"
            )
        return (
            "Khi bấm liên kết, bạn cho phép Moonys Security xác minh danh tính Discord "
            f"và thêm lại tài khoản của bạn vào {servers} để khôi phục thành viên. "
            "Bạn có thể rút quyền trong **Cài đặt người dùng → Ứng dụng được ủy quyền**."
        )

    def authorization_url(self, guild_id: int, user_id: int) -> str:
        destination = self._destination(guild_id)
        destination_id = destination.id if destination else None
        return self._issue_url(guild_id, user_id, destination_id, prompt="none")

    def _mac(self, nonce: str, verification: _Verification) -> str:
        value = (
            f"{verification.guild_id}:{verification.user_id}:"
            f"{verification.destination_id or 0}:{verification.prompt}:{nonce}"
        )
        return hmac.digest(self._state_key, value.encode(), "sha256").hex()

    def _issue_url(
        self, guild_id: int, user_id: int, destination_id: int | None, *, prompt: str
    ) -> str:
        now = monotonic()
        while self._pending:
            oldest = next(iter(self._pending.values()))
            if oldest.expires_at > now and len(self._pending) < MAX_PENDING_STATES:
                break
            self._pending.popitem(last=False)
        verification = _Verification(
            guild_id, user_id, destination_id, prompt, now + STATE_TTL
        )
        nonce = secrets.token_urlsafe(24)
        self._pending[nonce] = verification
        signed = self._mac(nonce, verification)
        query = urlencode(
            {
                "client_id": self._client_id,
                "response_type": "code",
                "redirect_uri": self.bot.settings.security_redirect_uri,
                "scope": SCOPES,
                "state": f"{guild_id}:{user_id}:{nonce}.{signed}",
                "prompt": prompt,
            },
            quote_via=quote,
        )
        return f"{DISCORD_AUTHORIZE}?{query}"

    def _consume_state(self, state: str) -> _Verification | None:
        if len(state) > 160 or not state.isascii():
            return None
        fields = state.split(":")
        if len(fields) != 3:
            return None
        guild_id, user_id, proof = fields
        nonce, separator, signature = proof.partition(".")
        pending = self._pending.get(nonce)
        if (
            not separator
            or pending is None
            or pending.expires_at <= monotonic()
            or guild_id != str(pending.guild_id)
            or user_id != str(pending.user_id)
            or not hmac.compare_digest(signature, self._mac(nonce, pending))
        ):
            return None
        return self._pending.pop(nonce)

    def _encrypt(self, value: str) -> str:
        return self._token_box.encrypt(value.encode()).hex()

    def _decrypt(self, value: str) -> str:
        try:
            return self._token_box.decrypt(bytes.fromhex(value)).decode()
        except (CryptoError, ValueError):
            raise OAuthError(
                "Bản ghi ủy quyền cũ cần được xác minh lại.", status=400, revoked=True
            ) from None

    def _apply_tokens(
        self, record: VerifiedMemberToken, tokens: OAuthTokens
    ) -> VerifiedMemberToken:
        return replace(
            record,
            access_token=self._encrypt(tokens.access_token),
            refresh_token=self._encrypt(tokens.refresh_token),
            expires_at=int(time()) + tokens.expires_in,
        )

    async def _refresh(
        self, record: VerifiedMemberToken, stop: asyncio.Event | None = None
    ) -> VerifiedMemberToken | None:
        previous = self._decrypt(record.refresh_token)
        tokens = await self._discord.tokens(
            {"grant_type": "refresh_token", "refresh_token": previous},
            previous_refresh=previous,
            stop=stop,
        )
        updated = self._apply_tokens(record, tokens)
        db = self.bot.db
        if await db.replace_verified_member(
            updated, expected_refresh_token=record.refresh_token
        ):
            return updated
        return await db.verified_member(record.user_id)

    async def has_valid_verification(self, guild_id: int, user_id: int) -> bool:
        db = self.bot.db
        async with self.bot.locks.for_key(("security_oauth", user_id)):
            if await db.security_blacklist_entry(user_id) is not None:
                return False
            record = await db.verified_member(user_id)
            if record is None or not record.allows_restore_to(guild_id):
                return False
            try:
                if record.expires_at <= time():
                    record = await self._refresh(record)
                if (
                    record is not None
                    and record.allows_restore_to(guild_id)
                    and record.expires_at > time()
                ):
                    account, _ = await self._discord.identity(
                        self._decrypt(record.access_token)
                    )
                    if account != user_id:
                        return False
                    return await db.security_blacklist_entry(user_id) is None
            except OAuthError as exc:
                if not exc.revoked:
                    log.info(
                        "Moonys Security chưa thể kiểm tra một ủy quyền (HTTP %s).",
                        exc.status,
                    )
            return False

    @staticmethod
    async def _grant(
        guild: discord.Guild,
        user_id: int,
        role: discord.Role,
        *,
        wait_for_screening: bool = False,
    ) -> discord.Member | None:
        try:
            member = await api("Tìm thành viên Discord", guild.fetch_member(user_id))
            if member.pending:
                if wait_for_screening:
                    return None
                raise OAuthError(
                    "Hãy hoàn tất bước sàng lọc thành viên trong Discord rồi bấm xác minh lại.",
                    status=409,
                )
            if role in member.roles:
                return None
            await add_roles_with_retry(
                member,
                role,
                action="Cấp vai trò thành viên",
                reason="Xác minh thành viên qua Moonys Security",
                sleep_fn=asyncio.sleep,
            )
            return member
        except Problem as exc:
            raise OAuthError(str(exc), status=409) from None

    @staticmethod
    def _current_role(guild: discord.Guild, config: GuildConfig) -> discord.Role:
        if not config.security_initialized or config.security_verify_channel_id is None:
            raise OAuthError("Máy chủ chưa hoàn tất thiết lập xác minh.", status=409)
        role = guild.get_role(config.security_member_role_id or 0)
        if role is None or not can_assign_security_member_role(role, config):
            raise OAuthError(
                "Quản trị viên cần kiểm tra vai trò thành viên.", status=409
            )
        return role

    async def restore_member(
        self,
        guild: discord.Guild,
        record: VerifiedMemberToken,
        role: discord.Role | None = None,
        *,
        stop: asyncio.Event | None = None,
        cross_server: bool = False,
    ) -> bool:
        db = self.bot.db
        user_id = record.user_id
        async with (
            self.bot.locks.for_key(("security_member", guild.id, user_id)),
            self.bot.locks.for_key(("security_oauth", user_id)),
        ):
            try:
                check_stopped(stop)
                current = await db.verified_member(user_id)
                if current is None:
                    return False
                if not cross_server and not current.allows_restore_to(guild.id):
                    return False
                if await db.security_blacklist_entry(user_id) is not None:
                    return False
                if current.expires_at <= time() + 60:
                    current = await self._refresh(current, stop)
                if current is None:
                    return False
                if not cross_server and not current.allows_restore_to(guild.id):
                    return False
                if await db.security_blacklist_entry(user_id) is not None:
                    return False
                config = await db.config(guild.id)
                target_role = role
                if not cross_server:
                    current_role = self._current_role(guild, config)
                    if target_role is None or current_role.id != target_role.id:
                        raise OAuthError("Vai trò thành viên đã thay đổi.", status=409)
                    target_role = current_role
                added = await self._join(
                    guild,
                    current,
                    config,
                    stop,
                    role=target_role,
                    cross_server=cross_server,
                )
                if await db.security_blacklist_entry(user_id) is not None:
                    return False
                if target_role is not None and not added:
                    await self._grant(
                        guild,
                        user_id,
                        target_role,
                        wait_for_screening=True,
                    )
                return added
            except RestoreStopped:
                return False

    async def _join(
        self,
        guild: discord.Guild,
        record: VerifiedMemberToken,
        config: GuildConfig,
        stop: asyncio.Event | None,
        *,
        role: discord.Role | None = None,
        cross_server: bool = False,
    ) -> bool:
        bot_token = self.bot.settings.security_bot_token
        if not bot_token:
            raise OAuthError("Moonys Security chưa được cấu hình.", status=503)
        access_token = self._decrypt(record.access_token)

        def mark_restore() -> None:
            if not cross_server:
                self._current_role(guild, config)
            self.bot.locks.mark_member_restore(guild.id, record.user_id)

        try:
            added = await self._discord.join(
                bot_token,
                guild.id,
                record.user_id,
                access_token,
                stop,
                mark_restore,
                role_ids=[role.id] if role is not None else None,
            )
        except RestoreStopped:
            self.bot.locks.clear_member_restore(guild.id, record.user_id)
            raise
        except OAuthError as exc:
            if exc.status != 503:
                self.bot.locks.clear_member_restore(guild.id, record.user_id)
            raise
        if not added:
            self.bot.locks.clear_member_restore(guild.id, record.user_id)
        return added

    async def handle_callback(self, request: web.Request) -> web.Response:
        issuer = request.query.get("iss")
        if issuer not in (None, "https://discord.com"):
            return _page("Liên kết xác minh không hợp lệ", RETRY_MESSAGE, 400)
        verification = self._consume_state(request.query.get("state", ""))
        if verification is None:
            return _page("Liên kết đã hết hạn hoặc đã được dùng", RETRY_MESSAGE, 400)
        code = request.query.get("code", "")
        error = request.query.get("error")
        if not code or error:
            return self._consent_page(verification, error)
        try:
            guild = await self._verify(verification, code)
        except OAuthError as exc:
            return _page("Chưa thể xác minh", str(exc), exc.status)
        except (PyMongoError, SQLiteError) as exc:
            log.error("Không thể hoàn tất xác minh (%s).", type(exc).__name__)
            return _page("Chưa thể xác minh", RETRY_MESSAGE, 503)
        return _page(
            "Xác minh thành công",
            f"Vai trò thành viên tại {guild.name} đã được cấp. Bạn có thể quay lại Discord.",
            link=("Mở Discord", f"https://discord.com/channels/{guild.id}"),
        )

    def _consent_page(
        self, verification: _Verification, error: str | None
    ) -> web.Response:
        if verification.prompt == "none" and error in {
            "access_denied",
            "consent_required",
            "interaction_required",
            "login_required",
        }:
            link = self._issue_url(
                verification.guild_id,
                verification.user_id,
                verification.destination_id,
                prompt="consent",
            )
            return _page(
                "Cần xác nhận trên Discord",
                "Mở Discord để xem và chấp thuận quyền xác minh cho Moonys Security.",
                link=("Tiếp tục xác minh với Discord", link),
            )
        return _page("Xác minh chưa hoàn tất", RETRY_MESSAGE, 400)

    async def _verify(self, verification: _Verification, code: str) -> discord.Guild:
        if not self.bot.is_ready():
            raise OAuthError(
                "Bot đang kết nối với Discord. " + RETRY_MESSAGE, status=503
            )
        guild = self.bot.get_guild(verification.guild_id)
        if guild is None:
            raise OAuthError("Bot hiện không có mặt trong máy chủ này.", status=404)
        db = self.bot.db
        async with self.bot.locks.for_key(
            ("security_member", guild.id, verification.user_id)
        ):
            config = await db.config(guild.id)
            self._current_role(guild, config)
            if await db.security_blacklist_entry(verification.user_id) is not None:
                raise OAuthError("Tài khoản này bị chặn xác minh.", status=403)
            async with self.bot.locks.for_key(("security_oauth", verification.user_id)):
                tokens = await self._discord.tokens(
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.bot.settings.security_redirect_uri,
                    }
                )
                user_id, username = await self._discord.identity(tokens.access_token)
                if user_id != verification.user_id:
                    raise OAuthError(
                        "Hãy dùng chính tài khoản đã bấm nút xác minh. "
                        + RETRY_MESSAGE,
                        status=403,
                    )
                if await db.security_blacklist_entry(user_id) is not None:
                    raise OAuthError("Tài khoản này bị chặn xác minh.", status=403)
                config = await db.config(guild.id)
                role = self._current_role(guild, config)
                record = self._apply_tokens(
                    VerifiedMemberToken(
                        user_id=user_id,
                        username=username,
                        verified_at=int(time()),
                        source_guild_id=guild.id,
                        restore_guild_id=verification.destination_id,
                    ),
                    tokens,
                )
                granted = await self._grant(guild, user_id, role)
                try:
                    await db.save_verified_member(record)
                except (PyMongoError, SQLiteError, asyncio.CancelledError):
                    if granted is not None:
                        await attempt(
                            "Khôi phục quyền sau khi lưu xác minh thất bại",
                            granted.remove_roles(
                                role,
                                reason="Không lưu được bản ghi xác minh Moonys Security",
                            ),
                        )
                    raise
        if config.security_log_channel_id:
            await log_event(
                guild,
                config.security_log_channel_id,
                "✅ Thành viên đã xác minh",
                f"<@{user_id}> đã xác minh và nhận vai trò {role.mention}.",
                Tone.SUCCESS,
            )
        return guild
