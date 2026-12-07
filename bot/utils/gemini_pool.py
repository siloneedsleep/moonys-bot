from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote

import aiohttp

from bot.config import (
    DEFAULT_GEMINI_KEYS_FILE,
    DEFAULT_VOICE_AI_FALLBACK_MODEL,
    DEFAULT_VOICE_AI_MODEL,
)
from bot.services.gemini_service import GeminiError

log = logging.getLogger(__name__)

T = TypeVar("T")

STANDARD_COOLDOWN_SECONDS = 65.0
DAILY_RPD_COOLDOWN_SECONDS = 900.0
TRANSIENT_BACKOFF_SECONDS = 0.5

_DAILY_QUOTA_MARKERS: tuple[str, ...] = (
    "perday",
    "per_day",
    "per day",
    "requests per day",
    "rpd",
    "daily",
    "generaterequestsperday",
)
_CONTENT_BLOCK_MARKERS: tuple[str, ...] = (
    "safety",
    "prohibited_content",
    "blocklist",
    "recitation",
)


def mask_gemini_key(key: str) -> str:
    cleaned = key.strip()
    if len(cleaned) > 10:
        return f"{cleaned[:6]}...{cleaned[-4:]}"
    if len(cleaned) > 4:
        return f"{cleaned[:2]}...{cleaned[-2:]}"
    return "***"


def _scrub_secret(text: str, raw_key: str) -> str:
    if raw_key and raw_key in text:
        return text.replace(raw_key, mask_gemini_key(raw_key))
    return text


def parse_gemini_keys_entries(
    keys_file: Path | str | None,
    env_api_key: str | None = None,
) -> list[tuple[int | None, str]]:
    entries: list[tuple[int | None, str]] = []
    seen: set[str] = set()

    if keys_file is not None:
        path = Path(keys_file)
        if path.is_file():
            try:
                raw_content = path.read_text(encoding="utf-8")
            except OSError as exc:
                log.warning("Không thể đọc tệp khóa Gemini %s: %s", path, exc)
                raw_content = ""
            for line_no, raw_line in enumerate(raw_content.splitlines(), start=1):
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                candidate = stripped.split("#", 1)[0].strip()
                if candidate and candidate not in seen:
                    seen.add(candidate)
                    entries.append((line_no, candidate))

    if env_api_key:
        clean_env = env_api_key.strip()
        if clean_env and clean_env not in seen:
            seen.add(clean_env)
            entries.append((None, clean_env))

    return entries


class GeminiAPIStatusError(Exception):
    def __init__(
        self,
        status_code: int,
        message: str = "",
        *,
        status_text: str = "",
        reason: str = "",
    ) -> None:
        self.status_code = int(status_code)
        self.status_text = status_text
        self.reason = reason
        super().__init__(message or f"HTTP {self.status_code}")


class GeminiKeyClient:
    def __init__(
        self,
        api_key: str,
        *,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self.masked_id = mask_gemini_key(self._api_key)
        self._session_factory = session_factory

    def __repr__(self) -> str:
        return f"GeminiKeyClient(masked_id={self.masked_id!r})"

    async def generate_content(
        self,
        model: str,
        *,
        contents: list[dict[str, Any]],
        system_instruction: str | None = None,
        generation_config: dict[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quote(model.strip(), safe='-._')}:generateContent"
        )
        body: dict[str, Any] = {"contents": contents}
        if system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        if generation_config:
            body["generationConfig"] = generation_config

        session_cls = self._session_factory or aiohttp.ClientSession
        async with (
            session_cls(timeout=aiohttp.ClientTimeout(total=timeout)) as session,
            session.post(
                url,
                headers={"x-goog-api-key": self._api_key},
                json=body,
            ) as response,
        ):
            if response.status == 200:
                payload: dict[str, Any] = await response.json()
                return payload

            err_msg = f"HTTP {response.status}"
            err_status = ""
            err_reason = ""
            try:
                err_data = await response.json()
                err_obj = err_data.get("error", {}) if isinstance(err_data, dict) else {}
                if isinstance(err_obj, dict):
                    err_msg = str(err_obj.get("message") or err_msg)
                    err_status = str(err_obj.get("status") or "")
                    details = err_obj.get("details")
                    if isinstance(details, list):
                        for item in details:
                            if isinstance(item, dict) and item.get("reason"):
                                err_reason = str(item["reason"])
                                break
            except (aiohttp.ClientError, ValueError, TypeError):
                pass

            raise GeminiAPIStatusError(
                response.status,
                _scrub_secret(err_msg, self._api_key),
                status_text=err_status,
                reason=err_reason,
            )


@dataclass(slots=True)
class KeyState:
    masked_id: str
    cooldown_until: float = 0.0
    dead: bool = False
    success_count: int = 0
    rate_limit_count: int = 0
    last_error: str = ""
    source_line: int | None = None
    _model_cooldowns: dict[str, float] = field(default_factory=dict, repr=False)

    def source_label(self) -> str:
        return f"Dòng #{self.source_line}" if self.source_line is not None else ".env"


@dataclass(slots=True, frozen=True)
class PoolStatusSnapshot:
    keys_file: str
    total_keys: int
    healthy_count: int
    cooling_count: int
    dead_count: int
    total_requests_served: int
    cooling_keys: tuple[tuple[str, str, int, str], ...]
    dead_keys: tuple[tuple[str, str, str], ...]


def _classify_exception(exc: Exception) -> tuple[str, int, bool]:
    status_code = int(
        getattr(exc, "status_code", 0)
        or getattr(exc, "status", 0)
        or getattr(exc, "code", 0)
        or 0
    )
    reason = str(getattr(exc, "reason", "") or "").upper()
    status_text = str(getattr(exc, "status_text", "") or "").upper()
    combined = f"{exc} {status_text} {reason}".lower()

    is_daily = any(marker in combined for marker in _DAILY_QUOTA_MARKERS)

    if (
        status_code == 429
        or "resource_exhausted" in combined
        or "429" in combined
        or "quota" in combined
        or "rate limit" in combined
    ):
        return ("rate_limit", 429, is_daily)

    if status_code == 404 or "not_found" in combined:
        return ("model_not_found", 404, False)

    if status_code in (500, 502, 503, 504) or any(
        token in combined for token in ("503", "500", "unavailable", "internal error")
    ):
        return ("transient", status_code or 503, False)

    if status_code in (401, 403) or reason in {"API_KEY_INVALID", "API_KEY_EXPIRED"} or any(
        token in combined
        for token in (
            "api_key_invalid",
            "api key not valid",
            "api key expired",
            "permission_denied",
            "unauthenticated",
            "revoked",
            "leaked",
            "403",
            "401",
        )
    ):
        return ("auth_dead", status_code or 403, False)

    if status_code == 400:
        if any(marker in combined for marker in _CONTENT_BLOCK_MARKERS):
            return ("blocked", 400, False)
        return ("bad_request", 400, False)

    if isinstance(exc, TimeoutError):
        return ("timeout", 0, False)

    return ("other", status_code, False)


class GeminiKeyPool:
    def __init__(
        self,
        keys_file: Path | str | None = DEFAULT_GEMINI_KEYS_FILE,
        env_api_key: str | None = None,
        *,
        default_primary_model: str = DEFAULT_VOICE_AI_MODEL,
        default_fallback_model: str | None = DEFAULT_VOICE_AI_FALLBACK_MODEL,
        use_default_fallbacks: bool = True,
        client_factory: Callable[[str], Any] | None = None,
        session_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.keys_file: Path | None = Path(keys_file) if keys_file is not None else None
        self.env_api_key = env_api_key.strip() if env_api_key else None
        self.default_primary_model = (
            (default_primary_model or DEFAULT_VOICE_AI_MODEL).strip()
            or DEFAULT_VOICE_AI_MODEL
        )
        clean_default_fb = (default_fallback_model or "").strip()
        self.default_fallback_model: str | None = clean_default_fb or None
        self._use_default_fallbacks = use_default_fallbacks
        self._session_factory = session_factory
        if client_factory is not None:
            self._client_factory: Callable[[str], Any] = client_factory
        elif session_factory is not None:
            self._client_factory = lambda raw_key: GeminiKeyClient(
                raw_key, session_factory=session_factory
            )
        else:
            self._client_factory = GeminiKeyClient
        self._clock = clock
        self._sleep = sleep_fn
        self._lock = asyncio.Lock()

        self._ordered_keys: list[str] = []
        self._states: dict[str, KeyState] = {}
        self._clients: dict[str, Any] = {}
        self._rr_index = 0
        self._last_mtime_ns: int | None = None

        self._sync_keys_unlocked()

    def _read_file_mtime_ns(self) -> int | None:
        if self.keys_file is None:
            return None
        try:
            return self.keys_file.stat().st_mtime_ns
        except OSError:
            return None

    def _sync_keys_unlocked(self) -> int:
        self._last_mtime_ns = self._read_file_mtime_ns()
        entries = parse_gemini_keys_entries(self.keys_file, self.env_api_key)
        new_order: list[str] = []
        active_set: set[str] = set()

        for line_no, raw_key in entries:
            new_order.append(raw_key)
            active_set.add(raw_key)
            existing = self._states.get(raw_key)
            if existing is None:
                self._states[raw_key] = KeyState(
                    masked_id=mask_gemini_key(raw_key),
                    source_line=line_no,
                )
            else:
                existing.source_line = line_no
            if raw_key not in self._clients:
                self._clients[raw_key] = self._client_factory(raw_key)

        for stale_key in list(self._states):
            if stale_key not in active_set:
                self._states.pop(stale_key, None)
                self._clients.pop(stale_key, None)

        self._ordered_keys = new_order
        if self._ordered_keys:
            self._rr_index %= len(self._ordered_keys)
        else:
            self._rr_index = 0
        return len(self._ordered_keys)

    def _maybe_auto_reload_unlocked(self) -> None:
        current_mtime = self._read_file_mtime_ns()
        if current_mtime != self._last_mtime_ns:
            before = len(self._ordered_keys)
            after = self._sync_keys_unlocked()
            log.info(
                "GeminiKeyPool hot-reloaded keys file (%d -> %d keys)",
                before,
                after,
            )

    async def reload(self) -> int:
        async with self._lock:
            count = self._sync_keys_unlocked()
            log.info("GeminiKeyPool reloaded: %d active keys", count)
            return count

    async def reset_errors(self) -> int:
        async with self._lock:
            self._maybe_auto_reload_unlocked()
            reset_count = 0
            for state in self._states.values():
                if state.dead or state.cooldown_until > 0 or state._model_cooldowns or state.last_error:
                    reset_count += 1
                state.dead = False
                state.cooldown_until = 0.0
                state._model_cooldowns.clear()
                state.last_error = ""
            return reset_count

    async def close(self) -> None:
        async with self._lock:
            self._clients.clear()

    @property
    def total_keys(self) -> int:
        self._maybe_auto_reload_unlocked()
        return len(self._ordered_keys)

    @property
    def has_available_keys(self) -> bool:
        self._maybe_auto_reload_unlocked()
        if not self._states:
            return self.total_keys > 0
        return any(not st.dead for st in self._states.values())

    def states_snapshot(self) -> list[KeyState]:
        now = self._clock()
        items: list[KeyState] = []
        for raw_key in self._ordered_keys:
            st = self._states[raw_key]
            items.append(
                KeyState(
                    masked_id=st.masked_id,
                    cooldown_until=st.cooldown_until if st.cooldown_until > now else 0.0,
                    dead=st.dead,
                    success_count=st.success_count,
                    rate_limit_count=st.rate_limit_count,
                    last_error=st.last_error,
                    source_line=st.source_line,
                )
            )
        return items

    async def snapshot(self) -> PoolStatusSnapshot:
        async with self._lock:
            self._maybe_auto_reload_unlocked()
            now = self._clock()
            healthy = 0
            cooling_list: list[tuple[str, str, int, str]] = []
            dead_list: list[tuple[str, str, str]] = []
            total_served = 0

            for raw_key in self._ordered_keys:
                st = self._states[raw_key]
                total_served += st.success_count
                if st.dead:
                    dead_list.append(
                        (st.source_label(), st.masked_id, st.last_error or "Invalid key")
                    )
                elif st.cooldown_until > now:
                    rem = max(1, round(st.cooldown_until - now))
                    cooling_list.append(
                        (st.source_label(), st.masked_id, rem, st.last_error or "429 Quota")
                    )
                else:
                    healthy += 1

            return PoolStatusSnapshot(
                keys_file=str(self.keys_file) if self.keys_file else ".env",
                total_keys=len(self._ordered_keys),
                healthy_count=healthy,
                cooling_count=len(cooling_list),
                dead_count=len(dead_list),
                total_requests_served=total_served,
                cooling_keys=tuple(cooling_list),
                dead_keys=tuple(dead_list),
            )

    def _select_next_key_unlocked(
        self,
        model: str,
        *,
        ignore_global_cooldown: bool,
        tried_keys: set[str],
    ) -> tuple[str, Any, KeyState] | None:
        total = len(self._ordered_keys)
        if total == 0:
            return None
        now = self._clock()
        for offset in range(total):
            idx = (self._rr_index + offset) % total
            raw_key = self._ordered_keys[idx]
            if raw_key in tried_keys:
                continue
            state = self._states[raw_key]
            if state.dead:
                continue
            if now < state._model_cooldowns.get(model, 0.0):
                continue
            if not ignore_global_cooldown and now < state.cooldown_until:
                continue
            self._rr_index = (idx + 1) % total
            return raw_key, self._clients[raw_key], state
        return None

    async def _run_model_pass(
        self,
        call_fn: Callable[[Any, str], Awaitable[T]],
        active_model: str,
        *,
        max_retries: int | None,
        ignore_global_cooldown: bool,
    ) -> tuple[bool, T | None, str]:
        async with self._lock:
            self._maybe_auto_reload_unlocked()
            total = len(self._ordered_keys)
        if total == 0:
            raise GeminiError("ask.missing")

        effective_retries = total if max_retries is None else int(max_retries)
        limit = max(1, min(effective_retries, total))
        tried_keys: set[str] = set()
        last_failure = "ask.quota"

        for _attempt in range(limit):
            async with self._lock:
                picked = self._select_next_key_unlocked(
                    active_model,
                    ignore_global_cooldown=ignore_global_cooldown,
                    tried_keys=tried_keys,
                )
            if picked is None:
                break

            raw_key, client, state = picked
            tried_keys.add(raw_key)

            try:
                result = await call_fn(client, active_model)
            except GeminiError as gem_exc:
                if gem_exc.key in {"ask.blocked", "ask.empty_response"}:
                    raise
                last_failure = gem_exc.key
                continue
            except Exception as exc:
                kind, code, is_daily = _classify_exception(exc)
                now = self._clock()

                if kind == "rate_limit":
                    cd = (
                        DAILY_RPD_COOLDOWN_SECONDS
                        if is_daily
                        else STANDARD_COOLDOWN_SECONDS
                    )
                    async with self._lock:
                        until = now + cd
                        state.cooldown_until = max(state.cooldown_until, until)
                        state._model_cooldowns[active_model] = until
                        state.rate_limit_count += 1
                        state.last_error = (
                            "429 Hạn mức ngày (15m)" if is_daily else "429 Hạn mức phút (65s)"
                        )
                    log.warning(
                        "Gemini key %s đạt giới hạn 429 trên model %s (cooldown %.0fs); xoay sang key kế tiếp",
                        state.masked_id,
                        active_model,
                        cd,
                    )
                    last_failure = "ask.quota"
                    continue

                if kind == "transient":
                    async with self._lock:
                        state.last_error = f"HTTP {code} Tạm thời"
                    log.warning(
                        "Gemini key %s gặp lỗi máy chủ tạm thời (HTTP %s); chờ 0.5s và đổi key",
                        state.masked_id,
                        code,
                    )
                    last_failure = "ask.failed"
                    await self._sleep(TRANSIENT_BACKOFF_SECONDS)
                    continue

                if kind == "auth_dead":
                    async with self._lock:
                        state.dead = True
                        state.last_error = f"HTTP {code} Khóa không hợp lệ/thu hồi"
                    log.warning(
                        "Gemini key %s bị đánh dấu DEAD (HTTP %s); xoay ngay sang key khác",
                        state.masked_id,
                        code,
                    )
                    last_failure = "ask.credentials"
                    continue

                if kind == "model_not_found":
                    return (False, None, "ask.model_unavailable")

                if kind == "blocked":
                    raise GeminiError("ask.blocked") from exc

                if kind == "bad_request":
                    raise GeminiError("ask.bad_request") from exc

                if kind == "timeout":
                    async with self._lock:
                        state.last_error = "Quá thời gian phản hồi"
                    last_failure = "ask.timeout"
                    continue

                async with self._lock:
                    state.last_error = type(exc).__name__
                log.warning(
                    "Gemini key %s gặp lỗi (%s); thử key kế tiếp",
                    state.masked_id,
                    type(exc).__name__,
                )
                last_failure = "ask.failed"
                continue

            async with self._lock:
                state.success_count += 1
                state.last_error = ""
            return (True, result, "")

        return (False, None, last_failure)

    def _resolve_model_chain(
        self,
        *,
        primary_model: str | None,
        model: str | None,
        fallback_model: str | None,
        extra_fallbacks: Sequence[str] = (),
    ) -> list[str]:
        chosen_primary = (
            (primary_model or model or self.default_primary_model).strip()
            or self.default_primary_model
        )
        candidates: list[str] = [chosen_primary]
        if self._use_default_fallbacks:
            if self.default_primary_model and self.default_primary_model != chosen_primary:
                candidates.append(self.default_primary_model)
            resolved_fb = (
                fallback_model.strip()
                if fallback_model is not None
                else (self.default_fallback_model or "")
            )
            if resolved_fb:
                candidates.append(resolved_fb)
            if (
                self.default_fallback_model
                and self.default_fallback_model != resolved_fb
            ):
                candidates.append(self.default_fallback_model)
        elif fallback_model:
            candidates.append(fallback_model.strip())

        for item in extra_fallbacks:
            cleaned = item.strip()
            if cleaned:
                candidates.append(cleaned)

        chain: list[str] = []
        seen: set[str] = set()
        for m in candidates:
            if m and m not in seen:
                seen.add(m)
                chain.append(m)
        return chain

    async def execute(
        self,
        call_fn: Callable[[Any, str], Awaitable[T]],
        *,
        primary_model: str | None = None,
        model: str | None = None,
        fallback_model: str | None = None,
        extra_fallbacks: Sequence[str] = (),
        max_retries: int | None = None,
    ) -> T:
        model_chain = self._resolve_model_chain(
            primary_model=primary_model,
            model=model,
            fallback_model=fallback_model,
            extra_fallbacks=extra_fallbacks,
        )
        err_key = "ask.failed"
        for pass_index, candidate_model in enumerate(model_chain):
            ok, value, pass_err = await self._run_model_pass(
                call_fn,
                candidate_model,
                max_retries=max_retries,
                ignore_global_cooldown=(pass_index > 0),
            )
            if ok:
                return value  # type: ignore[return-value]
            if pass_err:
                err_key = pass_err

        async with self._lock:
            if not self._ordered_keys:
                raise GeminiError("ask.missing")
            if all(st.dead for st in self._states.values()):
                raise GeminiError("ask.credentials")
            now = self._clock()
            if (
                any(not st.dead and st.cooldown_until > now for st in self._states.values())
                and err_key not in {"ask.timeout", "ask.model_unavailable"}
            ):
                err_key = "ask.quota"

        raise GeminiError(err_key or "ask.failed")
