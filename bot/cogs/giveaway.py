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
from bot.utils.i18n import DEFAULT_LANGUAGE, guild_lang, t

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
        raise Problem.from_key("giveaway.err.duration_empty")
    tokens = list(DURATION_TOKEN.finditer(text))
    if not tokens or "".join(m.group(0) for m in tokens).replace(
        " ", ""
    ) != text.replace(" ", ""):
        raise Problem.from_key("giveaway.err.duration_invalid")
    total = sum(int(m.group(1)) * DURATION_UNITS[m.group(2).lower()] for m in tokens)
    if not MIN_DURATION_SECONDS <= total <= MAX_DURATION_SECONDS:
        raise Problem.from_key("giveaway.err.duration_range")
    return total


def parse_message_id(raw: str) -> int:
    cleaned = raw.strip()
    if not cleaned.isdigit():
        raise Problem.from_key("giveaway.err.message_id")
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


def render_giveaway_embed(
    giveaway: GiveawayData, lang: str = DEFAULT_LANGUAGE
) -> discord.Embed:
    ended = giveaway.status != "active"
    entrants_count = len(giveaway.entrants)
    tickets_count = sum(max(1, int(w)) for w in giveaway.entrants.values())
    lines = [
        t(lang, "giveaway.card.prize", prize=giveaway.prize),
        t(lang, "giveaway.card.host", host_id=giveaway.host_id),
        t(lang, "giveaway.card.winners_count", count=giveaway.winners_count),
        t(
            lang,
            "giveaway.card.ended_at" if ended else "giveaway.card.ends",
            ts=giveaway.ends_at,
        ),
        t(
            lang,
            "giveaway.card.entrants",
            entrants=entrants_count,
            tickets=tickets_count,
        ),
    ]

    requirements: list[str] = []
    if giveaway.required_role:
        requirements.append(
            t(lang, "giveaway.card.req_role", role_id=giveaway.required_role)
        )
    if giveaway.min_account_days:
        requirements.append(
            t(lang, "giveaway.card.req_account", days=giveaway.min_account_days)
        )
    if giveaway.min_server_days:
        requirements.append(
            t(lang, "giveaway.card.req_server", days=giveaway.min_server_days)
        )
    if giveaway.entry_cost_mooncoin:
        requirements.append(
            t(lang, "giveaway.card.req_fee", cost=giveaway.entry_cost_mooncoin)
        )
    if requirements:
        lines.append(t(lang, "giveaway.card.req_header") + "\n• ".join(requirements))

    perks: list[str] = []
    if giveaway.bonus_role and giveaway.bonus_multiplier > 1:
        perks.append(
            t(
                lang,
                "giveaway.card.perk_bonus",
                role_id=giveaway.bonus_role,
                mult=giveaway.bonus_multiplier,
            )
        )
    if giveaway.auto_coin_payout:
        perks.append(
            t(lang, "giveaway.card.perk_payout", payout=giveaway.auto_coin_payout)
        )
    if perks:
        lines.append(t(lang, "giveaway.card.perks_header") + "\n• ".join(perks))

    if ended:
        if giveaway.winners:
            mentions = ", ".join(f"<@{uid}>" for uid in giveaway.winners)
            payout_note = (
                t(lang, "giveaway.card.payout_note", payout=giveaway.auto_coin_payout)
                if giveaway.paid_out and giveaway.auto_coin_payout
                else ""
            )
            lines.append(
                t(
                    lang,
                    "giveaway.card.winners_line",
                    mentions=mentions,
                    payout_note=payout_note,
                )
            )
        else:
            lines.append(t(lang, "giveaway.card.no_winners"))

    title = t(
        lang,
        "giveaway.card.title_ended" if ended else "giveaway.card.title_active",
        prize=giveaway.prize,
    )
    tone = (
        Tone.SUCCESS
        if (ended and giveaway.winners)
        else (Tone.WARN if ended else Tone.BRAND)
    )
    return EmbedFactory.build(title, "\n".join(lines), tone, lang=lang)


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
            raise Problem.from_key("giveaway.err.manager_only")
        return member

    @hybrid()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        prize="Giveaway prize",
        duration="Duration (e.g. 30s, 10m, 2h, 1d, 1d12h)",
        winners="Number of winners (1-50)",
        channel="Target channel (defaults to current channel)",
        required_role="Required role to enter",
        min_account_days="Minimum Discord account age in days",
        min_server_days="Minimum days in server",
        entry_cost_mooncoin="MoonCoin entry fee",
        bonus_role="Role receiving bonus tickets",
        bonus_multiplier="Ticket multiplier for bonus_role (1-20)",
        auto_coin_payout="MoonCoin automatically deposited to each winner",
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
        lang = config.language

        prize_text = prize.strip()
        if not 1 <= len(prize_text) <= 250:
            raise Problem.from_key("giveaway.err.prize_length")
        seconds = parse_duration(duration)
        if not 1 <= winners <= MAX_WINNERS:
            raise Problem.from_key(
                "giveaway.err.winners_range", max_winners=MAX_WINNERS
            )
        if not 0 <= min_account_days <= 3650 or not 0 <= min_server_days <= 3650:
            raise Problem.from_key("giveaway.err.days_range")
        if not 0 <= entry_cost_mooncoin <= MAX_AMOUNT:
            raise Problem.from_key(
                "giveaway.err.entry_cost_range", max_amount=MAX_AMOUNT
            )
        if not 0 <= auto_coin_payout <= MAX_AMOUNT:
            raise Problem.from_key("giveaway.err.payout_range", max_amount=MAX_AMOUNT)
        if not 1 <= bonus_multiplier <= MAX_BONUS_MULTIPLIER:
            raise Problem.from_key(
                "giveaway.err.bonus_range", max_bonus=MAX_BONUS_MULTIPLIER
            )
        if bonus_multiplier > 1 and bonus_role is None:
            raise Problem.from_key("giveaway.err.bonus_role_needed")
        if required_role and required_role.is_default():
            raise Problem.from_key("giveaway.err.required_role_everyone")
        if bonus_role and bonus_role.is_default():
            raise Problem.from_key("giveaway.err.bonus_role_everyone")

        target_channel = channel or ctx.channel
        if not isinstance(target_channel, discord.TextChannel):
            raise Problem.from_key("giveaway.err.text_channel")
        if target_channel.id == config.trap:
            raise Problem.from_key("giveaway.err.in_trap")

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
        # Persist the giveaway before attaching the join button so instant clicks always resolve in DB.
        message = await api(
            "Post giveaway",
            target_channel.send(embed=render_giveaway_embed(draft, lang)),
        )
        draft.id = message.id
        await self.bot.db.save(draft)
        try:
            await api(
                "Attach giveaway join button",
                message.edit(view=giveaway_view(guild.id, draft.id, lang=lang)),
            )
        except Problem:
            await self.bot.db.delete(draft)
            await attempt("Remove incomplete giveaway post", message.delete())
            raise

        await respond(
            ctx,
            t(lang, "giveaway.created_title"),
            t(
                lang,
                "giveaway.created_body",
                prize=draft.prize,
                channel=target_channel.mention,
                id=draft.id,
                ends_at=draft.ends_at,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @hybrid()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(message_id="Giveaway message ID to end immediately")
    async def gend(self, ctx: commands.Context, message_id: str) -> None:
        """End an active giveaway immediately and select winners."""
        await self._require_manager(ctx)
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        giveaway_id = parse_message_id(message_id)
        await acknowledge(ctx, True)
        ended = await self.finalize(guild, giveaway_id, scheduled=False)
        assert ended is not None
        winners_text = (
            ", ".join(f"<@{uid}>" for uid in ended.winners)
            if ended.winners
            else t(lang, "giveaway.no_valid_winners")
        )
        await respond(
            ctx,
            t(lang, "giveaway.ended_title"),
            t(
                lang,
                "giveaway.ended_body",
                prize=ended.prize,
                id=ended.id,
                winners=winners_text,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @hybrid()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        message_id="Finished giveaway message ID",
        winners="Optional number of new winners",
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
        lang = await guild_lang(self.bot, guild.id)
        giveaway_id = parse_message_id(message_id)
        if winners is not None and not 1 <= winners <= MAX_WINNERS:
            raise Problem.from_key(
                "giveaway.err.winners_range", max_winners=MAX_WINNERS
            )
        await acknowledge(ctx, True)

        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            existing = await self.bot.db.find(GiveawayData, guild.id, giveaway_id)
            if existing is None:
                raise Problem.from_key("giveaway.err.not_found")
            if existing.status == "active":
                raise Problem.from_key("giveaway.err.still_running")
            if not existing.entrants:
                raise Problem.from_key("giveaway.err.no_entrants")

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
                raise Problem.from_key("giveaway.err.no_eligible")

            async def update(tx: Transaction) -> GiveawayData:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if current is None or current.status == "active":
                    raise Problem.from_key("giveaway.err.cannot_reroll")
                current.winners = picked
                await tx.put(current)
                return current

            updated = await self.bot.db.run(update)

        mentions = ", ".join(f"<@{uid}>" for uid in updated.winners)
        note = (
            t(lang, "giveaway.reroll_payout_note")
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
                        t(lang, "giveaway.reroll_post_title"),
                        t(
                            lang,
                            "giveaway.reroll_post_body",
                            prize=updated.prize,
                            mentions=mentions,
                            note=note,
                        ),
                        Tone.SUCCESS,
                        lang=lang,
                    ),
                    allowed_mentions=discord.AllowedMentions(users=True),
                ),
            )
        await respond(
            ctx,
            t(lang, "giveaway.reroll_title"),
            t(
                lang,
                "giveaway.reroll_body",
                prize=updated.prize,
                id=updated.id,
                mentions=mentions,
            ),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    @hybrid()
    async def glist(self, ctx: commands.Context) -> None:
        """List all active giveaways in this server."""
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        rows = await self.bot.db.ranked(GiveawayData, guild.id, 100)
        active = [GiveawayData(**row) for row in rows if row.get("status") == "active"]
        active.sort(key=lambda g: g.ends_at)
        if not active:
            await respond(
                ctx,
                t(lang, "giveaway.list_title"),
                t(lang, "giveaway.list_empty"),
                Tone.BRAND,
                lang=lang,
            )
            return
        lines: list[str] = []
        for index, item in enumerate(active[:20], 1):
            link = (
                f"https://discord.com/channels/{guild.id}/{item.channel_id}/{item.id}"
            )
            extras: list[str] = []
            if item.entry_cost_mooncoin:
                extras.append(
                    t(lang, "giveaway.list_fee", cost=item.entry_cost_mooncoin)
                )
            if item.auto_coin_payout:
                extras.append(
                    t(lang, "giveaway.list_payout", payout=item.auto_coin_payout)
                )
            extra_text = f" • {', '.join(extras)}" if extras else ""
            lines.append(
                t(
                    lang,
                    "giveaway.list_item",
                    index=index,
                    prize=item.prize,
                    link=link,
                    id=item.id,
                    entrants=len(item.entrants),
                    winners=item.winners_count,
                    ends_at=item.ends_at,
                    extras=extra_text,
                )
            )
        await respond(
            ctx,
            t(lang, "giveaway.list_title"),
            "\n\n".join(lines),
            Tone.BRAND,
            lang=lang,
        )

    async def handle_join(
        self,
        interaction: discord.Interaction,
        guild: discord.Guild,
        giveaway_id: int,
    ) -> None:
        await acknowledge(interaction, True)
        lang = await guild_lang(self.bot, guild.id)
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else await api("Fetch member", guild.fetch_member(interaction.user.id))
        )
        if member.bot:
            raise Problem.from_key("giveaway.err.bots_banned")

        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            giveaway = await self.bot.db.find(GiveawayData, guild.id, giveaway_id)
            if (
                giveaway is None
                or giveaway.status != "active"
                or giveaway.ends_at <= int(self.clock())
            ):
                raise Problem.from_key("giveaway.err.ended")
            if str(member.id) in giveaway.entrants:
                tickets = giveaway.entrants[str(member.id)]
                raise Problem.from_key("giveaway.err.already_joined", tickets=tickets)

            role_ids = {r.id for r in member.roles}
            if giveaway.required_role and giveaway.required_role not in role_ids:
                raise Problem.from_key(
                    "giveaway.err.need_role", role_id=giveaway.required_role
                )

            now_dt = discord.utils.utcnow()
            if giveaway.min_account_days > 0:
                account_days = (now_dt - member.created_at).total_seconds() / 86400
                if account_days < giveaway.min_account_days:
                    raise Problem.from_key(
                        "giveaway.err.account_age", days=giveaway.min_account_days
                    )

            if giveaway.min_server_days > 0:
                if member.joined_at is None:
                    raise Problem.from_key("giveaway.err.server_join_unknown")
                server_days = (now_dt - member.joined_at).total_seconds() / 86400
                if server_days < giveaway.min_server_days:
                    raise Problem.from_key(
                        "giveaway.err.server_days", days=giveaway.min_server_days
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
                    raise Problem.from_key("giveaway.err.ended")
                if str(member.id) in current.entrants:
                    raise Problem.from_key("giveaway.err.already_joined_short")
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
                    embed=render_giveaway_embed(updated, lang),
                    view=giveaway_view(guild.id, updated.id, lang=lang),
                ),
            )

        details = [
            t(
                lang,
                "giveaway.joined_body",
                prize=updated.prize,
                weight=weight,
                entrants=len(updated.entrants),
            )
        ]
        if updated.entry_cost_mooncoin and remaining_balance is not None:
            details.append(
                t(
                    lang,
                    "giveaway.joined_fee",
                    cost=updated.entry_cost_mooncoin,
                    balance=remaining_balance,
                )
            )
        await respond(
            interaction,
            t(lang, "giveaway.joined_title"),
            "\n".join(details),
            Tone.SUCCESS,
            private=True,
            lang=lang,
        )

    async def finalize(
        self,
        guild: discord.Guild,
        giveaway_id: int,
        *,
        scheduled: bool = False,
    ) -> GiveawayData | None:
        lang = await guild_lang(self.bot, guild.id)
        async with self.bot.locks.for_key(("giveaway", guild.id, giveaway_id)):
            eligible = (
                {m.id for m in guild.members if not m.bot} if guild.chunked else None
            )

            async def complete(tx: Transaction) -> GiveawayData | None:
                current = await tx.find(GiveawayData, guild.id, giveaway_id)
                if current is None or current.status != "active":
                    if scheduled:
                        return None
                    raise Problem.from_key("giveaway.err.not_active")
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
                        embed=render_giveaway_embed(ended, lang),
                        view=giveaway_view(guild.id, ended.id, ended=True, lang=lang),
                    ),
                )
            except Problem as exc:
                log.warning("Could not edit ended giveaway %s: %s", ended.id, exc)

            if ended.winners:
                mentions = ", ".join(f"<@{uid}>" for uid in ended.winners)
                payout_line = (
                    t(lang, "giveaway.announce_payout", payout=ended.auto_coin_payout)
                    if ended.paid_out and ended.auto_coin_payout
                    else ""
                )
                await attempt(
                    "Announce giveaway winners",
                    channel.send(
                        content=mentions,
                        embed=EmbedFactory.build(
                            t(lang, "giveaway.announce_title"),
                            t(
                                lang,
                                "giveaway.announce_body",
                                prize=ended.prize,
                                mentions=mentions,
                                payout_line=payout_line,
                            ),
                            Tone.SUCCESS,
                            lang=lang,
                        ),
                        allowed_mentions=discord.AllowedMentions(users=True),
                    ),
                )
            else:
                await attempt(
                    "Announce empty giveaway",
                    channel.send(
                        embed=EmbedFactory.build(
                            t(lang, "giveaway.announce_empty_title"),
                            t(lang, "giveaway.announce_empty_body", prize=ended.prize),
                            Tone.WARN,
                            lang=lang,
                        )
                    ),
                )
        return ended


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Giveaway(bot))
