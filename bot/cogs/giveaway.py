from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.adapter import Transaction
from bot.database.models import GiveawayData, UserEconomy
from bot.services.ledger import MAX_AMOUNT, charge
from bot.ui.views import giveaway_view
from bot.utils.checks import (
    MoonCog,
    check_bot_owner,
    guild_of,
    hybrid,
    member_of,
    staff,
)
from bot.utils.discord_io import Problem, acknowledge, api, attempt, respond
from bot.utils.embed_factory import EmbedFactory, Tone

if TYPE_CHECKING:
    from bot.main import Moonys

log = logging.getLogger(__name__)
DURATION_TOKEN = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
DURATION_UNITS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}
MIN_DURATION_SECONDS = 5
MAX_DURATION_SECONDS = 365 * 86400
MAX_WINNERS = 50
MAX_BONUS_MULTIPLIER = 20


def parse_duration(raw: str) -> int:
    text = raw.strip().lower()
    if not text:
        raise Problem("Enter a duration such as 30s, 10m, 2h, 1d, or 1d12h.")
    tokens = list(DURATION_TOKEN.finditer(text))
    if not tokens or "".join(m.group(0) for m in tokens).replace(
        " ", ""
    ) != text.replace(" ", ""):
        raise Problem("Invalid duration format. Examples: 30s, 10m, 2h, 1d, 1d12h.")
    total = sum(int(m.group(1)) * DURATION_UNITS[m.group(2).lower()] for m in tokens)
    if not MIN_DURATION_SECONDS <= total <= MAX_DURATION_SECONDS:
        raise Problem("Duration must be between 5 seconds and 365 days.")
    return total


def parse_message_id(raw: str) -> int:
    cleaned = raw.strip()
    if not cleaned.isdigit():
        raise Problem("Enter a valid numeric giveaway message ID.")
    return int(cleaned)


def pick_weighted_winners(
    entrants: dict[str, int],
    count: int,
    rng: random.Random,
    *,
    eligible: set[int] | None = None,
    exclude: set[int] | None = None,
) -> list[int]:
    pool: dict[int, int] = {}
    for uid_str, weight in entrants.items():
        uid = int(uid_str)
        if eligible is not None and uid not in eligible:
            continue
        if exclude and uid in exclude:
            continue
        pool[uid] = max(1, int(weight))

    winners: list[int] = []
    target = min(max(1, count), len(pool))
    for _ in range(target):
        total = sum(pool.values())
        if total <= 0:
            break
        ticket = rng.randrange(total)
        acc = 0
        chosen = 0
        for uid, weight in pool.items():
            acc += weight
            if ticket < acc:
                chosen = uid
                break
        winners.append(chosen)
        pool.pop(chosen, None)
    return winners


def render_giveaway_embed(giveaway: GiveawayData) -> discord.Embed:
    ended = giveaway.status != "active"
    entrants_count = len(giveaway.entrants)
    tickets_count = sum(max(1, int(w)) for w in giveaway.entrants.values())
    lines = [
        f"**Phần thưởng:** {giveaway.prize}",
        f"**Người tổ chức:** <@{giveaway.host_id}>",
        f"**Số người thắng:** {giveaway.winners_count}",
        f"**{'Đã kết thúc' if ended else 'Kết thúc'}:** <t:{giveaway.ends_at}:R> (<t:{giveaway.ends_at}:F>)",
        f"**Tham gia:** **{entrants_count:,}** người ({tickets_count:,} phiếu)",
    ]

    requirements: list[str] = []
    if giveaway.required_role:
        requirements.append(f"Role yêu cầu: <@&{giveaway.required_role}>")
    if giveaway.min_account_days:
        requirements.append(f"Tuổi tài khoản >= **{giveaway.min_account_days}** ngày")
    if giveaway.min_server_days:
        requirements.append(
            f"Thời gian ở server >= **{giveaway.min_server_days}** ngày"
        )
    if giveaway.entry_cost_mooncoin:
        requirements.append(
            f"Phí tham gia: **{giveaway.entry_cost_mooncoin:,} MoonCoin**"
        )
    if requirements:
        lines.append("\n**Điều kiện tham gia:**\n• " + "\n• ".join(requirements))

    perks: list[str] = []
    if giveaway.bonus_role and giveaway.bonus_multiplier > 1:
        perks.append(
            f"Bonus: <@&{giveaway.bonus_role}> nhận **×{giveaway.bonus_multiplier}** phiếu"
        )
    if giveaway.auto_coin_payout:
        perks.append(
            f"Tự động cộng thưởng: **{giveaway.auto_coin_payout:,} MoonCoin** / người thắng"
        )
    if perks:
        lines.append("\n**Ưu đãi & Giải thưởng:**\n• " + "\n• ".join(perks))

    if ended:
        if giveaway.winners:
            mentions = ", ".join(f"<@{uid}>" for uid in giveaway.winners)
            payout_note = (
                f" • Đã cộng **{giveaway.auto_coin_payout:,} MoonCoin**"
                if giveaway.paid_out and giveaway.auto_coin_payout
                else ""
            )
            lines.append(f"\n**Người thắng cuộc:** {mentions}{payout_note}")
        else:
            lines.append("\n**Người thắng cuộc:** Không có người tham gia hợp lệ.")

    title = (
        f"🎉 Giveaway đã kết thúc • {giveaway.prize}"
        if ended
        else f"🎉 Giveaway • {giveaway.prize}"
    )
    tone = (
        Tone.SUCCESS
        if (ended and giveaway.winners)
        else (Tone.WARN if ended else Tone.BRAND)
    )
    return EmbedFactory.build(title, "\n".join(lines), tone)


class Giveaway(MoonCog):
    def __init__(self, bot: Moonys, clock: Callable[[], float] = time.time) -> None:
        super().__init__(bot)
        self.clock = clock
        self.random = random.SystemRandom()

    async def cog_load(self) -> None:
        if not self.check_giveaways.is_running():
            self.check_giveaways.start()

    async def cog_unload(self) -> None:
        if self.check_giveaways.is_running():
            self.check_giveaways.cancel()

    @tasks.loop(seconds=5)
    async def check_giveaways(self) -> None:
        try:
            await self.process_due()
        except Exception:
            log.exception("Giveaway scheduler tick failed")

    @check_giveaways.before_loop
    async def _before_check_giveaways(self) -> None:
        await self.bot.wait_until_ready()

    async def process_due(self) -> int:
        now = int(self.clock())
        rows = await self.bot.db.due(GiveawayData, now)
        processed = 0
        for row in rows:
            giveaway = GiveawayData(**row)
            guild = self.bot.get_guild(giveaway.guild_id)
            if guild is None:
                continue
            try:
                ended = await self.finalize(guild, giveaway.id, scheduled=True)
                if ended is not None:
                    processed += 1
            except Problem as exc:
                log.warning(
                    "Could not finalize giveaway %s in guild %s: %s",
                    giveaway.id,
                    guild.id,
                    exc,
                )
        return processed

    async def _require_manager(self, ctx: commands.Context) -> discord.Member:
        member = member_of(ctx)
        if await check_bot_owner(self.bot, member):
            return member
        config = await self.bot.db.config(guild_of(ctx).id)
        if not (staff(member, config) or member.guild_permissions.manage_guild):
            raise Problem(
                "Only server staff or members with Manage Server can manage giveaways."
            )
        return member

    @hybrid()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        prize="Giải thưởng giveaway",
        duration="Thời lượng (ví dụ: 30s, 10m, 2h, 1d, 1d12h)",
        winners="Số lượng người thắng (1-50)",
        channel="Kênh đăng giveaway (mặc định là kênh hiện tại)",
        required_role="Role bắt buộc để tham gia",
        min_account_days="Số ngày tuổi tài khoản Discord tối thiểu",
        min_server_days="Số ngày đã tham gia server tối thiểu",
        entry_cost_mooncoin="Phí tham gia bằng MoonCoin",
        bonus_role="Role nhận thêm phiếu rút thăm",
        bonus_multiplier="Hệ số nhân phiếu cho bonus_role (1-20)",
        auto_coin_payout="Số MoonCoin tự động cộng cho mỗi người thắng",
    )
    async def gcreate(
        self,
        ctx: commands.Context,
        prize: str,
        duration: str,
        winners: int = 1,
        channel: discord.TextChannel | None = None,
        required_role: discord.Role | None = None,
        min_account_days: int = 0,
        min_server_days: int = 0,
        entry_cost_mooncoin: int = 0,
        bonus_role: discord.Role | None = None,
        bonus_multiplier: int = 1,
        auto_coin_payout: int = 0,
    ) -> None:
        """Create a persistent database-backed giveaway."""
        host = await self._require_manager(ctx)
        guild = guild_of(ctx)
        config = await self.bot.db.config(guild.id)

        prize_text = prize.strip()
        if not 1 <= len(prize_text) <= 250:
            raise Problem("Prize must be between 1 and 250 characters.")
        seconds = parse_duration(duration)
        if not 1 <= winners <= MAX_WINNERS:
            raise Problem(f"Winners must be between 1 and {MAX_WINNERS}.")
        if not 0 <= min_account_days <= 3650 or not 0 <= min_server_days <= 3650:
            raise Problem("Day requirements must be between 0 and 3650.")
        if not 0 <= entry_cost_mooncoin <= MAX_AMOUNT:
            raise Problem(f"Entry cost must be between 0 and {MAX_AMOUNT:,} MoonCoin.")
        if not 0 <= auto_coin_payout <= MAX_AMOUNT:
            raise Problem(
                f"Auto coin payout must be between 0 and {MAX_AMOUNT:,} MoonCoin."
            )
        if not 1 <= bonus_multiplier <= MAX_BONUS_MULTIPLIER:
            raise Problem(
                f"Bonus multiplier must be between 1 and {MAX_BONUS_MULTIPLIER}."
            )
        if bonus_multiplier > 1 and bonus_role is None:
            raise Problem(
                "Select a bonus_role when bonus_multiplier is greater than 1."
            )
        if required_role and required_role.is_default():
            raise Problem("Select a required_role other than @everyone.")
        if bonus_role and bonus_role.is_default():
            raise Problem("Select a bonus_role other than @everyone.")

        target_channel = channel or ctx.channel
        if not isinstance(target_channel, discord.TextChannel):
            raise Problem("Choose a regular text channel for the giveaway.")
        if target_channel.id == config.trap:
            raise Problem(
                "Giveaways cannot be posted in the anti-scam honeypot channel."
            )

        await acknowledge(ctx, True)
        now = int(self.clock())
        draft = GiveawayData(
            guild_id=guild.id,
            id=0,
            channel_id=target_channel.id,
            host_id=host.id,
            prize=prize_text,
            winners_count=winners,
            ends_at=now + seconds,
            created_at=now,
            required_role=required_role.id if required_role else 0,
            min_account_days=min_account_days,
            min_server_days=min_server_days,
            entry_cost_mooncoin=entry_cost_mooncoin,
            bonus_role=bonus_role.id if bonus_role else 0,
            bonus_multiplier=bonus_multiplier if bonus_role else 1,
            auto_coin_payout=auto_coin_payout,
        )
        # Save the giveaway record before attaching the join button so immediate clicks always resolve in DB.
        message = await api(
            "Post giveaway",
            target_channel.send(embed=render_giveaway_embed(draft)),
        )
        draft.id = message.id
        await self.bot.db.save(draft)
        try:
            await api(
                "Attach giveaway join button",
                message.edit(view=giveaway_view(guild.id, draft.id)),
            )
        except Problem:
            await self.bot.db.delete(draft)
            await attempt("Remove incomplete giveaway post", message.delete())
            raise

        await respond(
            ctx,
            "Giveaway created",
            f"**{draft.prize}** đã được đăng tại {target_channel.mention}\n"
            f"ID: `{draft.id}` • Kết thúc <t:{draft.ends_at}:R>",
            Tone.SUCCESS,
            private=True,
        )

    @hybrid()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(message_id="ID tin nhắn giveaway cần kết thúc ngay")
    async def gend(self, ctx: commands.Context, message_id: str) -> None:
        """End an active giveaway immediately and select winners."""
        await self._require_manager(ctx)
        guild = guild_of(ctx)
        giveaway_id = parse_message_id(message_id)
        await acknowledge(ctx, True)
        ended = await self.finalize(guild, giveaway_id, scheduled=False)
        assert ended is not None
        winners_text = (
            ", ".join(f"<@{uid}>" for uid in ended.winners)
            if ended.winners
            else "Không có người tham gia hợp lệ."
        )
        await respond(
            ctx,
            "Giveaway ended",
            f"**{ended.prize}** (`{ended.id}`)\nNgười thắng: {winners_text}",
            Tone.SUCCESS,
            private=True,
        )

    @hybrid()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        message_id="ID tin nhắn giveaway đã kết thúc",
        winners="Số người thắng mới (mặc định dùng số người thắng gốc)",
    )
    async def greroll(
        self,
        ctx: commands.Context,
        message_id: str,
        winners: int | None = None,
    ) -> None:
        """Reroll winners for a finished giveaway."""
        await self._require_manager(ctx)
        guild = guild_of(ctx)
        giveaway_id = parse_message_id(message_id)
        if winners is not None and not 1 <= winners <= MAX_WINNERS:
            raise Problem(f"Winners must be between 1 and {MAX_WINNERS}.")
        await acknowledge(ctx, True)

        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            existing = await self.bot.db.find(GiveawayData, guild.id, giveaway_id)
            if existing is None:
                raise Problem("Giveaway not found.")
            if existing.status == "active":
                raise Problem("This giveaway is still running. Use /gend first.")
            if not existing.entrants:
                raise Problem("This giveaway has no entrants to reroll.")

            eligible = (
                {m.id for m in guild.members if not m.bot} if guild.chunked else None
            )
            count = winners or existing.winners_count
            previous = set(existing.winners)
            picked = pick_weighted_winners(
                existing.entrants,
                count,
                self.random,
                eligible=eligible,
                exclude=previous,
            )
            if len(picked) < count:
                fallback = pick_weighted_winners(
                    existing.entrants,
                    count - len(picked),
                    self.random,
                    eligible=eligible,
                    exclude=set(picked),
                )
                picked.extend(fallback)
            if not picked:
                raise Problem("No eligible entrants remain in this server.")

            async def update(tx: Transaction) -> GiveawayData:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if current is None or current.status == "active":
                    raise Problem("This giveaway cannot be rerolled right now.")
                current.winners = picked
                await tx.put(current)
                return current

            updated = await self.bot.db.run(update)

        mentions = ", ".join(f"<@{uid}>" for uid in updated.winners)
        note = (
            "\n*(Phần thưởng MoonCoin tự động đã được phát ở lần kết thúc ban đầu.)*"
            if updated.paid_out and updated.auto_coin_payout
            else ""
        )
        channel = guild.get_channel(updated.channel_id)
        if isinstance(channel, discord.TextChannel):
            await attempt(
                "Post giveaway reroll",
                channel.send(
                    content=mentions,
                    embed=EmbedFactory.build(
                        "🎲 Giveaway Reroll",
                        f"**Phần thưởng:** {updated.prize}\n"
                        f"**Người thắng mới:** {mentions}{note}",
                        Tone.SUCCESS,
                    ),
                    allowed_mentions=discord.AllowedMentions(users=True),
                ),
            )
        await respond(
            ctx,
            "Giveaway rerolled",
            f"**{updated.prize}** (`{updated.id}`)\nNgười thắng mới: {mentions}",
            Tone.SUCCESS,
            private=True,
        )

    @hybrid()
    async def glist(self, ctx: commands.Context) -> None:
        """List all active giveaways in this server."""
        guild = guild_of(ctx)
        rows = await self.bot.db.ranked(GiveawayData, guild.id, 100)
        active = [GiveawayData(**row) for row in rows if row.get("status") == "active"]
        active.sort(key=lambda g: g.ends_at)
        if not active:
            await respond(
                ctx,
                "Active giveaways",
                "Hiện không có giveaway nào đang diễn ra trong server.",
                Tone.BRAND,
            )
            return
        lines: list[str] = []
        for index, item in enumerate(active[:20], 1):
            link = (
                f"https://discord.com/channels/{guild.id}/{item.channel_id}/{item.id}"
            )
            extras: list[str] = []
            if item.entry_cost_mooncoin:
                extras.append(f"phí {item.entry_cost_mooncoin:,} MC")
            if item.auto_coin_payout:
                extras.append(f"thưởng {item.auto_coin_payout:,} MC")
            extra_text = f" • {', '.join(extras)}" if extras else ""
            lines.append(
                f"**{index}.** [{item.prize}]({link}) • `{item.id}`\n"
                f"   {len(item.entrants):,} tham gia • {item.winners_count} giải • kết thúc <t:{item.ends_at}:R>{extra_text}"
            )
        await respond(ctx, "Active giveaways", "\n\n".join(lines), Tone.BRAND)

    async def handle_join(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None:
        await acknowledge(interaction, True)
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else await api("Fetch member", guild.fetch_member(interaction.user.id))
        )
        if member.bot:
            raise Problem("Bots cannot enter giveaways.")

        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            giveaway = await self.bot.db.find(GiveawayData, guild.id, giveaway_id)
            if (
                giveaway is None
                or giveaway.status != "active"
                or giveaway.ends_at <= int(self.clock())
            ):
                raise Problem("Giveaway này đã kết thúc.")
            if str(member.id) in giveaway.entrants:
                tickets = giveaway.entrants[str(member.id)]
                raise Problem(f"Bạn đã tham gia giveaway này rồi ({tickets} phiếu).")

            role_ids = {r.id for r in member.roles}
            if giveaway.required_role and giveaway.required_role not in role_ids:
                raise Problem(
                    f"Bạn cần có role <@&{giveaway.required_role}> để tham gia giveaway này."
                )

            now_dt = discord.utils.utcnow()
            if giveaway.min_account_days > 0:
                account_days = (now_dt - member.created_at).total_seconds() / 86400
                if account_days < giveaway.min_account_days:
                    raise Problem(
                        f"Tài khoản Discord của bạn cần ít nhất **{giveaway.min_account_days}** ngày tuổi."
                    )

            if giveaway.min_server_days > 0:
                if member.joined_at is None:
                    raise Problem(
                        "Không thể xác minh thời gian tham gia server của bạn."
                    )
                server_days = (now_dt - member.joined_at).total_seconds() / 86400
                if server_days < giveaway.min_server_days:
                    raise Problem(
                        f"Bạn cần ở trong server ít nhất **{giveaway.min_server_days}** ngày."
                    )

            weight = (
                giveaway.bonus_multiplier
                if giveaway.bonus_role
                and giveaway.bonus_role in role_ids
                and giveaway.bonus_multiplier > 1
                else 1
            )

            async def enter(tx: Transaction) -> tuple[GiveawayData, int | None]:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if (
                    current is None
                    or current.status != "active"
                    or current.ends_at <= int(self.clock())
                ):
                    raise Problem("Giveaway này đã kết thúc.")
                if str(member.id) in current.entrants:
                    raise Problem("Bạn đã tham gia giveaway này rồi.")
                balance: int | None = None
                if current.entry_cost_mooncoin > 0:
                    wallet = await tx.get(UserEconomy, guild.id, member.id)
                    charge(wallet, current.entry_cost_mooncoin)
                    await tx.put(wallet)
                    balance = wallet.balance
                current.entrants[str(member.id)] = weight
                await tx.put(current)
                return current, balance

            updated, remaining_balance = await self.bot.db.run(enter)

        if interaction.message is not None:
            await attempt(
                "Update giveaway entrant count",
                interaction.message.edit(
                    embed=render_giveaway_embed(updated),
                    view=giveaway_view(guild.id, updated.id),
                ),
            )

        details = [
            f"Bạn đã tham gia **{updated.prize}** với **{weight}** phiếu rút thăm!",
            f"Tổng số người tham gia hiện tại: **{len(updated.entrants):,}**.",
        ]
        if updated.entry_cost_mooncoin and remaining_balance is not None:
            details.append(
                f"Đã trừ **{updated.entry_cost_mooncoin:,} MoonCoin** • Số dư còn lại: **{remaining_balance:,} MoonCoin**."
            )
        await respond(
            interaction,
            "🎉 Tham gia thành công",
            "\n".join(details),
            Tone.SUCCESS,
            private=True,
        )

    async def finalize(
        self,
        guild: discord.Guild,
        giveaway_id: int,
        *,
        scheduled: bool = False,
    ) -> GiveawayData | None:
        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            eligible = (
                {m.id for m in guild.members if not m.bot} if guild.chunked else None
            )

            async def complete(tx: Transaction) -> GiveawayData | None:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if current is None or current.status != "active":
                    if scheduled:
                        return None
                    raise Problem("Active giveaway not found.")
                picked = pick_weighted_winners(
                    current.entrants,
                    current.winners_count,
                    self.random,
                    eligible=eligible,
                )
                current.winners = picked
                current.status = "ended"
                if current.auto_coin_payout > 0 and picked and not current.paid_out:
                    for winner_id in picked:
                        wallet = await tx.get(UserEconomy, guild.id, winner_id)
                        wallet.balance += current.auto_coin_payout
                        await tx.put(wallet)
                    current.paid_out = True
                await tx.put(current)
                return current

            ended = await self.bot.db.run(complete)
            if ended is None:
                return None

        channel = guild.get_channel(ended.channel_id)
        if isinstance(channel, discord.TextChannel):
            try:
                original = await api(
                    "Fetch giveaway message", channel.fetch_message(ended.id)
                )
                await attempt(
                    "Update ended giveaway message",
                    original.edit(
                        embed=render_giveaway_embed(ended),
                        view=giveaway_view(guild.id, ended.id, ended=True),
                    ),
                )
            except Problem as exc:
                log.warning("Could not edit ended giveaway %s: %s", ended.id, exc)

            if ended.winners:
                mentions = ", ".join(f"<@{uid}>" for uid in ended.winners)
                payout_line = (
                    f"\n💰 Đã tự động cộng **{ended.auto_coin_payout:,} MoonCoin** vào ví mỗi người thắng!"
                    if ended.paid_out and ended.auto_coin_payout
                    else ""
                )
                await attempt(
                    "Announce giveaway winners",
                    channel.send(
                        content=mentions,
                        embed=EmbedFactory.build(
                            "🎉 Chúc mừng người thắng Giveaway!",
                            f"**Phần thưởng:** {ended.prize}\n"
                            f"**Người thắng:** {mentions}{payout_line}",
                            Tone.SUCCESS,
                        ),
                        allowed_mentions=discord.AllowedMentions(users=True),
                    ),
                )
            else:
                await attempt(
                    "Announce empty giveaway",
                    channel.send(
                        embed=EmbedFactory.build(
                            "🎉 Giveaway đã kết thúc",
                            f"**Phần thưởng:** {ended.prize}\nKhông có người tham gia hợp lệ.",
                            Tone.WARN,
                        )
                    ),
                )
        return ended


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Giveaway(bot))
