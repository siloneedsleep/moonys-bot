from __future__ import annotations

import random
from collections import Counter
from typing import Literal

import discord
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import BossRaid, UserEconomy, UserZooData
from bot.services.accounts import card
from bot.services.progression import checked_amount, gain, record_event
from bot.services.zoo import SPECIES, catch, convert, fight, fighters
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import MoonCog, guild_of, hybrid, restriction
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t


def counts(items) -> str:
    return (
        " · ".join(f"{SPECIES[k].emoji} ×{v}" for k, v in Counter(items).items() if v)
        or "∅"
    )


def cooldown(wallet: UserEconomy, action: str, now: int, seconds: int):
    ready = wallet.timers.get(action, -seconds) + seconds
    if now < ready:
        raise Problem.from_key("owo.wait", ready=ready)
    wallet.timers[action] = now


class RaidButton(discord.ui.Button):
    def __init__(self, cog, guild: int, round_id: int, lang: str):
        super().__init__(label=t(lang, "owo.attack"), emoji="⚔️")
        self.cog, self.guild, self.round_id, self.lang = cog, guild, round_id, lang

    async def callback(self, interaction: discord.Interaction):
        reason = await restriction(
            self.cog.bot, interaction.user, interaction.channel, "ECONOMY"
        )
        if reason:
            raise Problem(reason)
        await interaction.response.defer()
        raid, result = await self.cog.strike(
            self.guild, interaction.user.id, self.round_id
        )
        await ComponentV2Factory.edit_v2(
            interaction, self.cog.raid_view(raid, self.lang, result)
        )


class Animals(MoonCog):
    async def change(self, ctx, action):
        guild, uid = guild_of(ctx).id, ctx.author.id
        lang = await guild_lang(self.bot, guild)
        now = int(self.bot.ledger.clock())

        async def update(tx: Transaction):
            wallet = await tx.get(UserEconomy, guild, uid)
            zoo = await tx.get(UserZooData, guild, uid)
            result = action(wallet, zoo, now, lang)
            await tx.put(wallet)
            await tx.put(zoo)
            return result

        return await self.bot.db.mutate(guild, (uid,), update)

    async def hunt_animals(self, ctx):
        def hunt(wallet, zoo, now, lang):
            cooldown(wallet, "hunt", now, 15)
            rng = self.bot.ledger.random
            charm = wallet.inventory.get("charm", 0)
            caught = catch(
                zoo, rng, rng.randint(1, 3), wallet.luck_points + 5 * bool(charm)
            )
            record_event(wallet, "hunt", now)
            return counts(caught) + (
                " · " + t(lang, "economy.item_name.charm") if charm else ""
            )

        await card(ctx, "owo.task.hunt", await self.change(ctx, hunt))

    @hybrid("ECONOMY", with_app_command=False)
    async def zoo(self, ctx: commands.Context, user: discord.Member | None = None):
        """Xem thú theo độ hiếm và giá trị bộ sưu tập."""
        data = await self.bot.db.get(
            UserZooData, guild_of(ctx).id, (user or ctx.author).id
        )
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        value = sum(data.animals.get(k, 0) * s.price for k, s in SPECIES.items())
        lines = [
            f"{s.tier.title()} · {s.emoji} {s.name if lang == 'vi' else k.title()} ×{data.animals.get(k, 0)}"
            for k, s in SPECIES.items()
        ]
        await card(
            ctx,
            "Zoo",
            "\n".join(
                [f"⭐ {data.zoo_points:,} · {value:,} MC · ✨ {data.essence:,}", *lines]
            ),
        )

    async def trade(self, ctx, selector, amount, sacrifice):
        def change(wallet, zoo, now, lang):
            reward = convert(zoo, selector, amount, sacrifice)
            if sacrifice:
                zoo.essence += reward
            else:
                wallet.balance += reward
            return f"+{reward:,} {'✨' if sacrifice else 'MC'}"

        await card(ctx, "Zoo", await self.change(ctx, change))

    @hybrid("ECONOMY", with_app_command=False)
    async def sell(
        self, ctx: commands.Context, animal_or_tier: str, amount: str = "all"
    ):
        """Bán thú ngoài đội theo loài, độ hiếm hoặc all."""
        await self.trade(ctx, animal_or_tier, amount, False)

    @hybrid("ECONOMY", aliases=["sac"], with_app_command=False)
    async def sacrifice(
        self, ctx: commands.Context, animal_or_tier: str, amount: str = "all"
    ):
        """Đổi thú ngoài đội lấy tinh chất."""
        await self.trade(ctx, animal_or_tier, amount, True)

    @hybrid("ECONOMY", aliases=["dex", "owodex"], with_app_command=False)
    async def moondex(self, ctx: commands.Context, animal: str = "all"):
        """Tra mã loài, chỉ số, giá bán và tinh chất."""
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        rows = [
            f"{s.emoji} **{s.name if lang == 'vi' else key.title()}** ({key}) · {s.tier}\n♥ {s.hp} · ⚔ {s.atk} · {s.price} MC · ✨ {s.essence}"
            for key, s in SPECIES.items()
            if animal.lower() in ("all", key, s.tier, s.emoji)
        ]
        await card(ctx, "MoonDex", "\n".join(rows) or "∅")

    async def open_boxes(self, ctx, raw, crates):
        def change(wallet, zoo, now, lang):
            rng = self.bot.ledger.random
            field = "weapon_crates" if crates else "lootboxes"
            n = checked_amount(raw, getattr(zoo, field))
            if n > 100:
                raise Problem.from_key("owo.batch")
            setattr(zoo, field, getattr(zoo, field) - n)
            if crates:
                for _ in range(n):
                    zoo.weapons[str(zoo.next_weapon)] = rng.randint(2, 18)
                    zoo.next_weapon += 1
                return f"⚔️ ×{n}"
            return counts(catch(zoo, rng, n, wallet.luck_points))

        await card(ctx, "Zoo", await self.change(ctx, change))

    @hybrid("ECONOMY", aliases=["lb"])
    async def lootbox(self, ctx: commands.Context, amount: str = "1"):
        """Mở hộp thú đã nhặt khi săn."""
        await self.open_boxes(ctx, amount, False)

    @hybrid("ECONOMY")
    async def crate(self, ctx: commands.Context, amount: str = "1"):
        """Mở thùng vũ khí."""
        await self.open_boxes(ctx, amount, True)

    @hybrid("ECONOMY", aliases=["wp"], with_app_command=False)
    async def weapon(self, ctx: commands.Context):
        """Xem mã và sức mạnh của vũ khí."""
        zoo = await self.bot.db.get(UserZooData, guild_of(ctx).id, ctx.author.id)
        await card(
            ctx,
            "Zoo",
            "\n".join(f"⚔️ #{wid} · +{atk} ATK" for wid, atk in zoo.weapons.items())
            or "∅",
        )

    @hybrid("ECONOMY", with_app_command=False)
    async def equip(
        self, ctx: commands.Context, weapon_id: str, slot: commands.Range[int, 1, 3]
    ):
        """Trang bị vũ khí cho một vị trí trong đội."""

        def change(wallet, zoo, now, lang):
            if weapon_id not in zoo.weapons or slot > len(zoo.team):
                raise Problem.from_key("owo.slot")
            zoo.equipped = {
                pet: wid for pet, wid in zoo.equipped.items() if wid != weapon_id
            }
            zoo.equipped[zoo.team[slot - 1]] = weapon_id
            return f"{SPECIES[zoo.team[slot - 1]].emoji} ⚔️ #{weapon_id}"

        await card(ctx, "Zoo", await self.change(ctx, change))

    @hybrid("ECONOMY", aliases=["dis"], with_app_command=False)
    async def dismantle(self, ctx: commands.Context, weapon_id: str):
        """Tháo vũ khí chưa trang bị để lấy tinh chất."""

        def change(wallet, zoo, now, lang):
            if weapon_id not in zoo.weapons or weapon_id in zoo.equipped.values():
                raise Problem.from_key("owo.slot")
            value = zoo.weapons.pop(weapon_id)
            zoo.essence += value
            return f"✨ +{value}"

        await card(ctx, "Zoo", await self.change(ctx, change))

    @hybrid("ECONOMY", with_app_command=False)
    async def team(
        self,
        ctx: commands.Context,
        action: Literal["view", "add", "remove"] = "view",
        animal: str = "",
    ):
        """Chọn tối đa ba loài thú để chiến đấu."""

        def change(wallet, zoo, now, lang):
            key = animal.lower()
            if action == "add":
                if len(zoo.team) == 3 or key in zoo.team or not zoo.animals.get(key):
                    raise Problem.from_key("owo.slot")
                zoo.team.append(key)
            elif action == "remove":
                if key not in zoo.team:
                    raise Problem.from_key("owo.slot")
                zoo.team.remove(key)
                zoo.equipped.pop(key, None)
            return (
                "\n".join(
                    f"{i}. {SPECIES[k].emoji} {zoo.names.get(k, k)} · {zoo.pet_xp.get(k, 0)} EXP"
                    for i, k in enumerate(zoo.team, 1)
                )
                or "∅"
            )

        await card(ctx, "Zoo", await self.change(ctx, change))

    @hybrid("ECONOMY", with_app_command=False)
    async def rename(
        self, ctx: commands.Context, slot: commands.Range[int, 1, 3], *, new_name: str
    ):
        """Đặt tên cho thú trong đội."""

        def change(wallet, zoo, now, lang):
            if slot > len(zoo.team) or not (1 <= len(new_name.strip()) <= 32):
                raise Problem.from_key("owo.slot")
            zoo.names[zoo.team[slot - 1]] = discord.utils.escape_markdown(
                new_name.strip()
            )
            return (
                f"{SPECIES[zoo.team[slot - 1]].emoji} {zoo.names[zoo.team[slot - 1]]}"
            )

        await card(ctx, "Zoo", await self.change(ctx, change))

    @hybrid("ECONOMY", aliases=["bt"])
    async def battle(self, ctx: commands.Context, user: discord.Member | None = None):
        """Đấu đội thú hoang hoặc đội của người chơi khác."""
        guild, uid = guild_of(ctx).id, ctx.author.id
        if user and (user.bot or user.id == uid):
            raise Problem.from_key("economy.err.choose_other")

        async def duel(tx: Transaction):
            zoo = await tx.get(UserZooData, guild, uid)
            wallet = await tx.get(UserEconomy, guild, uid)
            now = int(self.bot.ledger.clock())
            cooldown(wallet, "battle", now, 30)
            team = fighters(zoo)
            rng = self.bot.ledger.random
            wild = rng.choice(list(SPECIES))
            foes = (
                fighters(await tx.get(UserZooData, guild, user.id))
                if user
                else [(wild, SPECIES[wild].hp, SPECIES[wild].atk)]
            )
            won, log = fight(team, foes, rng)
            for k in zoo.team:
                zoo.pet_xp[k] = zoo.pet_xp.get(k, 0) + (12 if won else 4)
            reward = 40 if won else 5
            record_event(wallet, "battle", now, 10 if won else 3)
            wallet.balance += reward
            await tx.put(wallet)
            await tx.put(zoo)
            return "\n".join([*log[-6:], f"{'🏆' if won else '🏳️'} +{reward} MC"])

        await card(
            ctx,
            "owo.task.battle",
            await self.bot.db.mutate(guild, (uid, user.id if user else uid), duel),
        )

    @hybrid("ECONOMY", aliases=["ah"], with_app_command=False)
    async def autohunt(
        self, ctx: commands.Context, minutes: commands.Range[int, 1, 120] | None = None
    ):
        """Thuê đội săn theo phút hoặc nhận thú đã săn."""

        def change(wallet, zoo, now, lang):
            if zoo.autohunt_ready:
                if now < zoo.autohunt_ready:
                    return f"⏳ <t:{zoo.autohunt_ready}:R>"
                caught = catch(
                    zoo,
                    random.Random(zoo.autohunt_seed),
                    zoo.autohunt_minutes,
                    wallet.luck_points,
                )
                zoo.autohunt_ready = zoo.autohunt_minutes = 0
                record_event(wallet, "hunt", now)
                return counts(caught)
            if minutes is None:
                return t(lang, "owo.autohunt_cost")
            if wallet.balance < minutes * 8 or zoo.essence < minutes:
                raise Problem.from_key("owo.autohunt_cost")
            wallet.balance -= minutes * 8
            zoo.essence -= minutes
            zoo.autohunt_seed = self.bot.ledger.random.getrandbits(32)
            zoo.autohunt_ready = now + minutes * 60
            zoo.autohunt_minutes = minutes
            return f"⏳ <t:{zoo.autohunt_ready}:R>"

        await card(ctx, "AutoHunt", await self.change(ctx, change))

    def raid_view(self, raid, lang, result=""):
        row = discord.ui.ActionRow(RaidButton(self, raid.guild_id, raid.round_id, lang))
        return ComponentV2Factory.build_card(
            title=f"🐲 Boss #{raid.round_id}",
            sections=[f"♥ {raid.hp}/1000", result],
            action_rows=[row],
            lang=lang,
            timeout=600,
        )

    async def strike(self, guild: int, uid: int, round_id: int):
        db = self.bot.db
        # Recheck contributors inside the transaction so every rewarded wallet is locked.
        while True:
            snapshot = await db.get(BossRaid, guild)
            ids = tuple(map(int, snapshot.damage))

            async def attack(tx: Transaction, snapshot=snapshot):
                raid = await tx.get(BossRaid, guild)
                if raid.round_id != round_id:
                    raise Problem.from_key("owo.raid_closed")
                if set(raid.damage) != set(snapshot.damage):
                    return None
                zoo = await tx.get(UserZooData, guild, uid)
                wallet = await tx.get(UserEconomy, guild, uid)
                cooldown(wallet, "boss", int(self.bot.ledger.clock()), 10)
                damage = min(raid.hp, sum(p[2] for p in fighters(zoo)))
                raid.hp -= damage
                raid.damage[str(uid)] = raid.damage.get(str(uid), 0) + damage
                result = f"<@{uid}> ⚔️ −{damage}"
                await tx.put(wallet)
                if raid.hp == 0:
                    for player, points in raid.damage.items():
                        account = await tx.get(UserEconomy, guild, int(player))
                        account.balance += points
                        gain(account, max(1, points // 5))
                        await tx.put(account)
                    result += " · 🏆 1000 MC"
                    raid = BossRaid(guild, round_id=round_id + 1)
                await tx.put(raid)
                return raid, result

            result = await db.mutate(guild, (0, uid, *ids), attack)
            if result is not None:
                return result

    @hybrid("ECONOMY", with_app_command=False)
    async def boss(self, ctx: commands.Context):
        """Cùng đánh boss và chia thưởng theo sát thương."""
        guild = guild_of(ctx).id
        raid = await self.bot.db.get(BossRaid, guild)
        await ComponentV2Factory.send_v2(
            ctx, self.raid_view(raid, await guild_lang(self.bot, guild))
        )


async def setup(bot):
    await bot.add_cog(Animals(bot))
