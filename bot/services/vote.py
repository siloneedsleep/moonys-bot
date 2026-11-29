from __future__ import annotations

import hashlib
import hmac

import discord
import regex

from bot.database.models import VotePollRecord

BADGES = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟")
_CUSTOM_EMOJI = regex.compile(r"<a?:[A-Za-z0-9_]{2,32}:\d{15,20}>")


def parse_vote_options(raw: str) -> list[dict[str, str]]:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not 2 <= len(lines) <= 10:
        raise ValueError("Cần từ 2 đến 10 lựa chọn.")
    result: list[dict[str, str]] = []
    for index, line in enumerate(lines):
        first, separator, rest = line.partition(" ")
        emoji = BADGES[index]
        if separator and rest.strip() and (
            _CUSTOM_EMOJI.fullmatch(first)
            or (regex.fullmatch(r"\X", first) and regex.search(r"\p{Emoji}", first))
        ):
            emoji, line = first, rest.strip()
        label = discord.utils.escape_mentions(line.strip())
        if not label or len(label) > 120:
            raise ValueError("Mỗi lựa chọn phải có từ 1 đến 120 ký tự.")
        result.append({"emoji": emoji, "label": label})
    return result


def toggle_ballot(poll: VotePollRecord, user_id: int, option: int, *, secret: str = "") -> bool:
    if poll.closed or user_id <= 0 or not 0 <= option < len(poll.options):
        raise ValueError("Bình chọn hoặc lựa chọn không còn khả dụng.")
    if poll.anonymous:
        if not secret:
            raise ValueError("Chưa có khóa bảo vệ phiếu ẩn danh.")
        payload = f"{poll.guild_id}:{poll.id}:{user_id}".encode()
        key = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    else:
        key = str(user_id)
    previous = set(poll.votes.get(key, []))
    if poll.multiple:
        updated = previous ^ {option}
    else:
        updated = set() if previous == {option} else {option}
    if updated:
        poll.votes[key] = sorted(updated)
    else:
        poll.votes.pop(key, None)
    return option in updated


def count_votes(poll: VotePollRecord) -> list[int]:
    return [sum(index in choices for choices in poll.votes.values()) for index in range(len(poll.options))]


def winning_options(poll: VotePollRecord) -> set[int]:
    counts = count_votes(poll)
    best = max(counts, default=0)
    return {index for index, count in enumerate(counts) if count == best} if best else set()


def public_voters(poll: VotePollRecord) -> list[list[int]]:
    if poll.anonymous:
        raise PermissionError("Bình chọn này ẩn danh; danh sách người bỏ phiếu không được hiển thị.")
    return [[int(user) for user, choices in poll.votes.items() if index in choices] for index in range(len(poll.options))]
