from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

import aiohttp

DISCORD_API = "https://discord.com/api/v10"
DISCORD_AUTHORIZE = "https://discord.com/oauth2/authorize"
SCOPES = "identify guilds.join"


class OAuthError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status: int = 502,
        revoked: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.revoked = revoked


class RestoreStopped(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OAuthTokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_in: int


def check_stopped(stop: asyncio.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise RestoreStopped


async def _wait(delay: float, stop: asyncio.Event | None) -> None:
    if stop is None:
        await asyncio.sleep(delay)
        return
    try:
        async with asyncio.timeout(delay):
            await stop.wait()
    except TimeoutError:
        return
    raise RestoreStopped


async def wait_with_stop(delay: float, stop: asyncio.Event | None) -> None:
    await _wait(delay, stop)


def _retry_delay(header: str | None, body: dict[str, Any]) -> float:
    delays = []
    for value in (header, body.get("retry_after")):
        if not isinstance(value, (str, float, int)):
            continue
        try:
            delay = float(value)
        except ValueError:
            continue
        if math.isfinite(delay) and delay >= 0:
            delays.append(delay)
    return max(delays, default=2.0)


class DiscordOAuth:
    def __init__(
        self, session: aiohttp.ClientSession, client_id: str, client_secret: str
    ) -> None:
        self._session = session
        self._client_auth = aiohttp.BasicAuth(client_id, client_secret)
        self._retry_at: dict[str, float] = {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        bucket: str,
        stop: asyncio.Event | None = None,
        before_request: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        for _ in range(4):
            await self._wait_for_bucket(bucket, stop)
            if before_request is not None:
                before_request()
            try:
                async with self._session.request(
                    method, f"{DISCORD_API}{path}", allow_redirects=False, **kwargs
                ) as response:
                    try:
                        data = await response.json()
                    except (aiohttp.ContentTypeError, ValueError):
                        data = {}
                    payload = data if isinstance(data, dict) else {}
                    if response.status != 429:
                        return response.status, payload
                    limited = "global" if payload.get("global") is True else bucket
                    if response.headers.get("X-RateLimit-Global") == "true":
                        limited = "global"
                    self._retry_at[limited] = max(
                        self._retry_at.get(limited, 0.0),
                        monotonic()
                        + _retry_delay(response.headers.get("Retry-After"), payload),
                    )
            except (aiohttp.ClientError, TimeoutError):
                raise OAuthError(
                    "Hiện không thể kết nối với Discord.", status=503
                ) from None
        raise OAuthError("Discord đang giới hạn tần suất. Hãy thử lại sau.", status=429)

    async def _wait_for_bucket(self, bucket: str, stop: asyncio.Event | None) -> None:
        while True:
            check_stopped(stop)
            now = monotonic()
            delay = (
                max(
                    self._retry_at.get(bucket, now),
                    self._retry_at.get("global", now),
                )
                - now
            )
            if delay <= 0:
                return
            if delay > 300:
                raise OAuthError(
                    "Discord đang giới hạn tần suất. Hãy thử lại sau.", status=429
                )
            await _wait(delay, stop)

    async def tokens(
        self,
        form: dict[str, str],
        *,
        previous_refresh: str = "",
        stop: asyncio.Event | None = None,
    ) -> OAuthTokens:
        status, payload = await self._request(
            "POST",
            "/oauth2/token",
            bucket="oauth",
            auth=self._client_auth,
            data=form,
            stop=stop,
        )
        if status != 200:
            if payload.get("error") == "invalid_grant":
                raise OAuthError(
                    "Ủy quyền Discord đã hết hiệu lực. Hãy xác minh lại.",
                    status=400,
                    revoked=True,
                )
            raise OAuthError("Discord từ chối trao đổi mã xác minh.")
        access = payload.get("access_token")
        refresh = payload.get("refresh_token") or previous_refresh
        expiry = payload.get("expires_in")
        scope = payload.get("scope")
        if (
            not isinstance(access, str)
            or not access
            or not isinstance(refresh, str)
            or not refresh
            or not isinstance(expiry, int)
            or expiry <= 0
            or (
                (scope is not None or not previous_refresh)
                and (
                    not isinstance(scope, str)
                    or not set(SCOPES.split()).issubset(scope.split())
                )
            )
        ):
            raise OAuthError("Discord chưa cấp đủ quyền xác minh. Hãy thử lại.")
        return OAuthTokens(access, refresh, expiry)

    async def identity(self, access_token: str) -> tuple[int, str]:
        status, payload = await self._request(
            "GET",
            "/users/@me",
            bucket="identify",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        user_id = payload.get("id")
        username = payload.get("username")
        if status == 401:
            raise OAuthError(
                "Ủy quyền Discord đã hết hiệu lực. Hãy xác minh lại.",
                status=400,
                revoked=True,
            )
        if (
            status != 200
            or not isinstance(user_id, str)
            or not user_id.isascii()
            or not user_id.isdecimal()
            or len(user_id) > 20
            or not isinstance(username, str)
            or payload.get("bot") is True
        ):
            raise OAuthError("Không thể xác nhận tài khoản người dùng Discord.")
        return int(user_id), username

    async def join(
        self,
        bot_token: str,
        guild_id: int,
        user_id: int,
        access_token: str,
        stop: asyncio.Event | None,
        before_request: Callable[[], None],
        *,
        role_ids: Sequence[int] | None = None,
    ) -> bool:
        body: dict[str, Any] = {"access_token": access_token}
        if role_ids:
            body["roles"] = [str(rid) for rid in role_ids]
        status, payload = await self._request(
            "PUT",
            f"/guilds/{guild_id}/members/{user_id}",
            bucket=f"guild:{guild_id}:join",
            headers={"Authorization": f"Bot {bot_token}"},
            json=body,
            stop=stop,
            before_request=before_request,
        )
        if status in (201, 204):
            return status == 201
        if payload.get("code") in (50025, 50026):
            raise OAuthError(
                "Ủy quyền Discord đã hết hiệu lực. Thành viên cần xác minh lại.",
                status=status,
                revoked=True,
            )
        raise OAuthError(
            f"Discord từ chối khôi phục thành viên (HTTP {status}).", status=status
        )
