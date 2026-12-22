from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any, Literal

import discord
from discord.ext import commands

from bot.database.adapter import Transaction
from bot.database.models import (
    BossRaid,
    DailyQuestProgress,
    HuntbotState,
    UserEconomy,
    UserZooData,
)
from bot.economy.config import ECON, vn_date_str
from bot.economy.engine import (
    add_wallet_cash,
    apply_xp_gain,
    checked_amount,
    dismantle_weapon,
    manual_hunt,
    record_daily_action,
    sell_or_sacrifice_animals,
    set_animal_lock,
    start_or_claim_huntbot,
    sync_zoo_wallet,
    upgrade_huntbot_trait,
)
from bot.services.accounts import card
from bot.services.zoo import SPECIES, catch_animals, fight, fighters
from bot.ui.economy_v2 import build_earn_v2_card, build_huntbot_v2_card
from bot.ui.v2_factory import ComponentV2Factory
from bot.utils.checks import (
    MoonCog,
    guild_of,
    hybrid,
    is_owner_equivalent,
    restriction,
)
from bot.utils.discord_io import Problem
from bot.utils.i18n import guild_lang, t

if TYPE_CHECKING:
    from bot.main import Moonys


def counts(items: Any) -> str:
    counter = items if isinstance(items, Counter) else Counter(items)
    return (
        " · ".join(
            f"{SPECIES[k].emoji} ×{v}"
            for k, v in counter.items()
            if v and k in SPECIES
        )
        or "∅"
    )


def cooldown(wallet: UserEconomy, action: str, now: int, seconds: int) -> None:
    ready = wallet.timers.get(action, -seconds) + seconds
    if now < ready:
        raise Problem.from_key("owo.wait", ready=ready)
    wallet.timers[action] = now


class RaidButton(discord.ui.Button[Any]):
    def __init__(self, cog: Animals, guild: int, round_id: int, lang: str) -> None:
        super().__init__(label=t(lang, "owo.attack"), emoji="⚔️")
        self.cog, self.guild, self.round_id, self.lang = cog, guild, round_id, lang

    async def callback(self, interaction: discord.Interaction) -> None:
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
    async def change(self, ctx: commands.Context[Any], action: Any) -> Any:
        guild, uid = guild_of(ctx).id, ctx.author.id
        lang = await guild_lang(self.bot, guild)
        now = int(self.bot.ledger.clock())

        async def update(tx: Transaction) -> Any:
            wallet = await tx.get(UserEconomy, guild, uid)
            zoo = await tx.get(UserZooData, guild, uid)
            sync_zoo_wallet(wallet, zoo)
            result = action(wallet, zoo, now, lang)
            await tx.put(wallet)
            await tx.put(zoo)
            return result

        return await self.bot.db.mutate(guild, (uid,), update)

    async def hunt_animals(self, ctx: commands.Context[Any]) -> None:
        guild = guild_of(ctx)
        lang = await guild_lang(self.bot, guild.id)
        now = float(self.bot.ledger.clock())
        rng = self.bot.ledger.random

        outcome = await self.bot.db.mutate(
            guild.id,
            (ctx.author.id,),
            lambda tx: manual_hunt(tx, guild.id, ctx.author.id, now=now, rng=rng),
        )
        wallet = await self.bot.db.get(UserEconomy, guild.id, ctx.author.id)
        parts = [f"{counts(outcome.caught)} · −{outcome.cost_paid} MC"]
        if outcome.lootbox_dropped:
            parts.append(f"🎁 +1 {t(lang, 'economy.item_name.lootbox')}")
        if outcome.charm_used:
            parts.append(t(lang, "economy.item_name.charm"))
        if outcome.checklist_bonus_coins > 0:
            parts.append(f"✅ +{outcome.checklist_bonus_coins:,} MC")
        v2_card = build_earn_v2_card(
            guild, ctx.author, "hunt", " · ".join(parts), wallet, lang=lang
        )
        await ComponentV2Factory.send_v2(ctx, v2_card, action="Gửi kết quả săn thú")

    @hybrid("ECONOMY", with_app_command=False)
    async def zoo(
        self, ctx: commands.Context, user: discord.Member | None = None
    ) -> None:
        """Xem thú theo độ hiếm, trạng thái khóa và giá trị bộ sưu tập."""
        guild = guild_of(ctx)
        guild_id = guild.id
        target_user = user or ctx.author
        target_id = target_user.id
        is_owner = await is_owner_equivalent(self.bot, guild, target_user)
        wallet = await self.bot.db.get(UserEconomy, guild_id, target_id)
        data = await self.bot.db.get(UserZooData, guild_id, target_id)
        sync_zoo_wallet(wallet, data)
        lang = await guild_lang(self.bot, guild_id)
        locked_set = set(data.locked_animals)
        value = sum(data.animals.get(k, 0) * s.price for k, s in SPECIES.items())
        lines = [
            (
                f"{'🔒 ' if k in locked_set else ''}{s.tier.title()} · {s.emoji} "
                f"{s.name if lang == 'vi' else k.title()} ×{data.animals.get(k, 0)}"
            )
            for k, s in SPECIES.items()
        ]
        summary = (
            f"⭐ {data.zoo_points:,} · 💰 {value:,} MC · ✨ ∞ · 📦 ∞ · 🧰 ∞ · 🧩 ∞"
            if is_owner
            else f"⭐ {data.zoo_points:,} · 💰 {value:,} MC · ✨ {wallet.essence:,} · "
            f"📦 {wallet.lootboxes:,} · 🧰 {wallet.weapon_crates:,} · 🧩 {wallet.weapon_shards:,}"
        )
        await card(ctx, "Zoo", "\n".join([summary, *lines]))

    @hybrid("ECONOMY", name="zoolock", aliases=["petlock", "lockpet"], with_app_command=False)
    async def lock(self, ctx: commands.Context, animal: str) -> None:
        """Khóa thú để không bị bán (/sell) hoặc hiến tế (/sacrifice)."""
        def do_lock(
            wallet: UserEconomy, zoo: UserZooData, now: int, lang: str
        ) -> str:
            del wallet, now
            changed = set_animal_lock(zoo, animal, locked=True)
            labels = ", ".join(f"{SPECIES[k].emoji} `{k}`" for k in changed)
            return t(lang, "owo.locked_ok", animals=labels)

        await card(ctx, "Zoo", await self.change(ctx, do_lock))

    @hybrid("ECONOMY", name="zoounlock", aliases=["petunlock", "unlockpet"], with_app_command=False)
    async def unlock(self, ctx: commands.Context, animal: str) -> None:
        """Mở khóa thú để cho phép bán (/sell) hoặc hiến tế (/sacrifice)."""
        def do_unlock(
            wallet: UserEconomy, zoo: UserZooData, now: int, lang: str
        ) -> str:
            del wallet, now
            changed = set_animal_lock(zoo, animal, locked=False)
            labels = ", ".join(f"{SPECIES[k].emoji} `{k}`" for k in changed)
            return t(lang, "owo.unlocked_ok", animals=labels)

        await card(ctx, "Zoo", await self.change(ctx, do_unlock))

    async def trade(
        self,
        ctx: commands.Context[Any],
        selector: str,
        amount: str,
        sacrifice: bool,
    ) -> None:
        guild_id = guild_of(ctx).id
        now = self.bot.ledger.clock()
        reward, count_used = await self.bot.db.mutate(
            guild_id,
            (ctx.author.id,),
            lambda tx: sell_or_sacrifice_animals(
                tx,
                guild_id,
                ctx.author.id,
                selector,
                amount,
                sacrifice=sacrifice,
                now=now,
            ),
        )
        unit = "✨ Essence" if sacrifice else "MC"
        await card(ctx, "Zoo", f"×{count_used:,} → **+{reward:,} {unit}**")

    @hybrid("ECONOMY", with_app_command=False)
    async def sell(
        self, ctx: commands.Context, animal_or_tier: str, amount: str = "all"
    ) -> None:
        """Bán thú không bị khóa để nhận MoonCoin cố định."""
        await self.trade(ctx, animal_or_tier, amount, False)

    @hybrid("ECONOMY", aliases=["sac"], with_app_command=False)
    async def sacrifice(
        self, ctx: commands.Context, animal_or_tier: str, amount: str = "all"
    ) -> None:
        """Hiến tế thú không bị khóa để nhận Essence nâng Huntbot."""
        await self.trade(ctx, animal_or_tier, amount, True)

    @hybrid("ECONOMY", aliases=["dex", "owodex"], with_app_command=False)
    async def moondex(
        self, ctx: commands.Context, animal: str = "all"
    ) -> None:
        """Tra mã loài, chỉ số, giá bán và tinh chất."""
        lang = await guild_lang(self.bot, guild_of(ctx).id)
        rows = [
            f"{s.emoji} **{s.name if lang == 'vi' else key.title()}** ({key}) · {s.tier}\n♥ {s.hp} · ⚔ {s.atk} · {s.price:,} MC · ✨ {s.essence:,}"
            for key, s in SPECIES.items()
            if animal.lower() in ("all", key, s.tier, s.emoji)
        ]
        await card(ctx, "MoonDex", "\n".join(rows) or "∅")

    async def open_boxes(
        self, ctx: commands.Context[Any], raw: str, crates: bool
    ) -> None:
        guild = guild_of(ctx)
        guild_id = guild.id
        uid = ctx.author.id
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        now = float(self.bot.ledger.clock())
        rng = self.bot.ledger.random

        async def update(tx: Transaction) -> str:
            wallet = await tx.get(UserEconomy, guild_id, uid)
            zoo = await tx.get(UserZooData, guild_id, uid)
            sync_zoo_wallet(wallet, zoo)
            field = "weapon_crates" if crates else "lootboxes"
            available = 100 if is_owner else getattr(wallet, field)
            n = checked_amount(raw, available)
            if n > 100:
                raise Problem.from_key("owo.batch")
            if not is_owner:
                setattr(wallet, field, available - n)
                setattr(zoo, field, available - n)
            if crates:
                minted: list[str] = []
                for _ in range(n):
                    wid = str(zoo.next_weapon)
                    atk = rng.randint(3, 21)
                    zoo.weapons[wid] = atk
                    zoo.next_weapon += 1
                    minted.append(f"⚔️ #{wid} (+{atk} ATK)")
                summary = "\n".join(minted[:10]) if len(minted) <= 10 else f"⚔️ ×{n}"
            else:
                caught = catch_animals(zoo, rng, n, luck=wallet.luck_points)
                summary = counts(caught)

            progress = await tx.get(DailyQuestProgress, guild_id, uid)
            await record_daily_action(
                tx, wallet, progress, "open_box", amount=n, now=now, rng=rng
            )
            await tx.put(progress)
            await tx.put(zoo)
            await tx.put(wallet)
            return summary

        await card(ctx, "Zoo", await self.bot.db.mutate(guild_id, (uid,), update))

    @hybrid("ECONOMY", aliases=["lb"], with_app_command=False)
    async def lootbox(
        self, ctx: commands.Context, amount: str = "1"
    ) -> None:
        """Mở hộp thú (Lootbox)."""
        await self.open_boxes(ctx, amount, False)

    @hybrid("ECONOMY", with_app_command=False)
    async def crate(self, ctx: commands.Context, amount: str = "1") -> None:
        """Mở hộp vũ khí (Weapon Crate)."""
        await self.open_boxes(ctx, amount, True)

    @hybrid("ECONOMY", aliases=["wp"], with_app_command=False)
    async def weapon(self, ctx: commands.Context) -> None:
        """Xem mã vũ khí, sức mạnh và mảnh Weapon Shards."""
        guild = guild_of(ctx)
        guild_id = guild.id
        is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
        wallet = await self.bot.db.get(UserEconomy, guild_id, ctx.author.id)
        zoo = await self.bot.db.get(UserZooData, guild_id, ctx.author.id)
        sync_zoo_wallet(wallet, zoo)
        equipped_ids = set(zoo.equipped.values())
        rows = [
            f"{'🛡️ ' if wid in equipped_ids else ''}⚔️ #{wid} · +{atk} ATK"
            for wid, atk in zoo.weapons.items()
        ]
        header = (
            "🧩 Weapon Shards: **∞**"
            if is_owner
            else f"🧩 Weapon Shards: **{wallet.weapon_shards:,}**"
        )
        await card(ctx, "Zoo", "\n".join([header, *(rows or ["∅"])]))

    @hybrid("ECONOMY", with_app_command=False)
    async def equip(
        self, ctx: commands.Context, weapon_id: str, slot: commands.Range[int, 1, 3]
    ) -> None:
        """Trang bị vũ khí cho một vị trí trong đội."""
        def do_equip(
            wallet: UserEconomy, zoo: UserZooData, now: int, lang: str
        ) -> str:
            del wallet, now, lang
            wid = weapon_id.strip().lstrip("#")
            if wid not in zoo.weapons or slot > len(zoo.team):
                raise Problem.from_key("owo.slot")
            zoo.equipped = {
                pet: w for pet, w in zoo.equipped.items() if w != wid
            }
            zoo.equipped[zoo.team[slot - 1]] = wid
            return f"{SPECIES[zoo.team[slot - 1]].emoji} ⚔️ #{wid}"

        await card(ctx, "Zoo", await self.change(ctx, do_equip))

    @hybrid("ECONOMY", aliases=["dis"], with_app_command=False)
    async def dismantle(self, ctx: commands.Context, weapon_id: str) -> None:
        """Tháo vũ khí chưa trang bị để nhận Weapon Shards."""
        guild_id = guild_of(ctx).id
        lang = await guild_lang(self.bot, guild_id)
        shards = await self.bot.db.mutate(
            guild_id,
            (ctx.author.id,),
            lambda tx: dismantle_weapon(tx, guild_id, ctx.author.id, weapon_id),
        )
        await card(
            ctx,
            "Zoo",
            t(lang, "owo.dismantled_shards", shards=shards),
        )

    @hybrid("ECONOMY", with_app_command=False)
    async def team(
        self,
        ctx: commands.Context,
        action: Literal["view", "add", "remove"] = "view",
        animal: str = "",
    ) -> None:
        """Chọn tối đa ba loài thú để chiến đấu."""
        def do_team(
            wallet: UserEconomy, zoo: UserZooData, now: int, lang: str
        ) -> str:
            del wallet, now, lang
            key = animal.lower().strip()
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
                    if k in SPECIES
                )
                or "∅"
            )

        await card(ctx, "Zoo", await self.change(ctx, do_team))

    @hybrid("ECONOMY", with_app_command=False)
    async def rename(
        self, ctx: commands.Context, slot: commands.Range[int, 1, 3], *, new_name: str
    ) -> None:
        """Đặt tên cho thú trong đội."""
        def do_rename(
            wallet: UserEconomy, zoo: UserZooData, now: int, lang: str
        ) -> str:
            del wallet, now, lang
            if slot > len(zoo.team) or not (1 <= len(new_name.strip()) <= 32):
                raise Problem.from_key("owo.slot")
            zoo.names[zoo.team[slot - 1]] = discord.utils.escape_markdown(
                new_name.strip()
            )
            return f"{SPECIES[zoo.team[slot - 1]].emoji} {zoo.names[zoo.team[slot - 1]]}"

        await card(ctx, "Zoo", await self.change(ctx, do_rename))

    @hybrid("ECONOMY", aliases=["bt"], with_app_command=False)
    async def battle(
        self, ctx: commands.Context, user: discord.Member | None = None
    ) -> None:
        """Đấu PvE nhanh (15s cooldown, 5% rơi Weapon Crate khi thắng) hoặc đấu bạn bè."""
        guild_id, uid = guild_of(ctx).id, ctx.author.id
        lang = await guild_lang(self.bot, guild_id)
        if user and (user.bot or user.id == uid):
            raise Problem.from_key("economy.err.choose_other")

        async def duel(tx: Transaction) -> str:
            zoo = await tx.get(UserZooData, guild_id, uid)
            wallet = await tx.get(UserEconomy, guild_id, uid)
            sync_zoo_wallet(wallet, zoo)
            now = int(self.bot.ledger.clock())
            cooldown(wallet, "battle", now, ECON.BATTLE_COOLDOWN_SECONDS)
            team = fighters(zoo, allow_fallback=user is None)
            rng = self.bot.ledger.random
            wild = rng.choice(list(SPECIES))
            foes = (
                fighters(await tx.get(UserZooData, guild_id, user.id))
                if user
                else [(wild, SPECIES[wild].hp, SPECIES[wild].atk)]
            )
            won, battle_log = fight(team, foes, rng)
            for k in zoo.team:
                zoo.pet_xp[k] = zoo.pet_xp.get(k, 0) + (12 if won else 4)
            reward = 40 if won else 5
            add_wallet_cash(wallet, reward)
            await tx.log_economy_ledger(
                guild_id,
                uid,
                delta=reward,
                account="wallet",
                reason="battle_win" if won else "battle_consolation",
                balance_after=wallet.wallet,
                ts=now,
            )

            crate_dropped = False
            if won and user is None:
                today_vn = vn_date_str(now)
                if wallet.battle_crates_day_vn != today_vn:
                    wallet.battle_crates_day_vn = today_vn
                    wallet.battle_crates_today = 0
                if (
                    wallet.battle_crates_today < ECON.WEAPON_CRATE_DAILY_CAP
                    and rng.random() < ECON.WEAPON_CRATE_DROP_CHANCE
                ):
                    wallet.battle_crates_today += 1
                    wallet.weapon_crates += 1
                    zoo.weapon_crates = wallet.weapon_crates
                    crate_dropped = True

                progress = await tx.get(DailyQuestProgress, guild_id, uid)
                await record_daily_action(
                    tx, wallet, progress, "battle", amount=1, now=now, rng=rng
                )
                await tx.put(progress)

            await apply_xp_gain(
                tx,
                wallet,
                10 if won else 3,
                now=now,
                clamp_daily=True,
                preserve_first_chat=True,
            )
            await tx.put(zoo)
            await tx.put(wallet)

            tail = f"{'🏆' if won else '🏳️'} +{reward} MC"
            if crate_dropped:
                tail += f" · 🧰 +1 {t(lang, 'economy.item_name.weapon_crate')}"
            return "\n".join([*battle_log[-6:], tail])

        await card(
            ctx,
            "owo.task.battle",
            await self.bot.db.mutate(
                guild_id, (uid, user.id if user else uid), duel
            ),
        )

    @hybrid("ECONOMY", aliases=["hb", "autohunt", "ah"], with_app_command=False)
    async def huntbot(
        self,
        ctx: commands.Context,
        action_or_budget: str | None = None,
        trait: str = "",
        levels: int = 1,
    ) -> None:
        """Tự động săn thú Huntbot trả trước MoonCoin và nâng cấp 6 trait bằng Essence."""
        guild = guild_of(ctx)
        uid = ctx.author.id
        lang = await guild_lang(self.bot, guild.id)
        now = float(self.bot.ledger.clock())
        rng = self.bot.ledger.random

        first = str(action_or_budget).strip().lower() if action_or_budget is not None else ""
        if first in {"upgrade", "up"}:
            if not trait.strip():
                raise Problem.from_key("owo.huntbot_trait")
            is_owner = await is_owner_equivalent(self.bot, guild, ctx.author)
            norm_trait, before_lv, after_lv, spent = await self.bot.db.mutate(
                guild.id,
                (uid,),
                lambda tx: upgrade_huntbot_trait(
                    tx,
                    guild.id,
                    uid,
                    trait,
                    max(1, int(levels)),
                    infinite_resources=is_owner,
                ),
            )
            user = await self.bot.db.get(UserEconomy, guild.id, uid)
            state = await self.bot.db.get(HuntbotState, guild.id, uid)
            headline = t(
                lang,
                "owo.huntbot_upgraded",
                trait=norm_trait.title(),
                before=before_lv,
                after=after_lv,
                spent=spent,
            )
            v2_card = build_huntbot_v2_card(
                guild, ctx.author, user, state, headline=headline, lang=lang
            )
            await ComponentV2Factory.send_v2(ctx, v2_card, action="Nâng cấp Huntbot")
            return

        budget = None if first in {"", "status", "claim"} else first
        res = await self.bot.db.mutate(
            guild.id,
            (uid,),
            lambda tx: start_or_claim_huntbot(
                tx, guild.id, uid, budget, now=now, rng=rng
            ),
        )
        status = res["status"]
        headline = ""
        if status == "started":
            headline = t(
                lang,
                "owo.huntbot_started",
                animals=res["animals"],
                cost=res["cost_paid"],
                ends=res["ends_at"],
            )
        elif status == "claimed":
            headline = t(
                lang,
                "owo.huntbot_claimed",
                caught=counts(res["caught"]),
                essence=res["essence_bonus"],
            )
        v2_card = build_huntbot_v2_card(
            guild,
            ctx.author,
            res["user"],
            res["state"],
            headline=headline,
            lang=lang,
        )
        await ComponentV2Factory.send_v2(ctx, v2_card, action="Gửi bảng Huntbot")

    def raid_view(self, raid: BossRaid, lang: str, result: str = "") -> Any:
        row = discord.ui.ActionRow(RaidButton(self, raid.guild_id, raid.round_id, lang))
        return ComponentV2Factory.build_card(
            title=f"🐲 Boss #{raid.round_id}",
            sections=[f"♥ {raid.hp}/1000", result],
            action_rows=[row],
            lang=lang,
            timeout=600,
        )

    async def strike(self, guild: int, uid: int, round_id: int) -> tuple[BossRaid, str]:
        db = self.bot.db
        while True:
            snapshot = await db.get(BossRaid, guild)
            ids = tuple(map(int, snapshot.damage))

            async def attack(
                tx: Transaction, snapshot: BossRaid = snapshot
            ) -> tuple[BossRaid, str] | None:
                raid = await tx.get(BossRaid, guild)
                if raid.round_id != round_id:
                    raise Problem.from_key("owo.raid_closed")
                if set(raid.damage) != set(snapshot.damage):
                    return None
                zoo = await tx.get(UserZooData, guild, uid)
                wallet = await tx.get(UserEconomy, guild, uid)
                now = int(self.bot.ledger.clock())
                cooldown(wallet, "boss", now, 10)
                damage = min(raid.hp, sum(p[2] for p in fighters(zoo)))
                raid.hp -= damage
                raid.damage[str(uid)] = raid.damage.get(str(uid), 0) + damage
                result = f"<@{uid}> ⚔️ −{damage}"
                await tx.put(wallet)
                if raid.hp == 0:
                    for player, points in raid.damage.items():
                        pid = int(player)
                        account = await tx.get(UserEconomy, guild, pid)
                        add_wallet_cash(account, points)
                        await tx.log_economy_ledger(
                            guild,
                            pid,
                            delta=points,
                            account="wallet",
                            reason="boss_raid_reward",
                            balance_after=account.wallet,
                            ts=now,
                        )
                        await apply_xp_gain(
                            tx,
                            account,
                            max(1, points // 5),
                            now=now,
                            clamp_daily=True,
                            preserve_first_chat=True,
                        )
                        await tx.put(account)
                    result += " · 🏆 1000 MC"
                    raid = BossRaid(guild, round_id=round_id + 1)
                await tx.put(raid)
                return raid, result

            outcome = await db.mutate(guild, (0, uid, *ids), attack)
            if outcome is not None:
                return outcome

    @hybrid("ECONOMY", with_app_command=False)
    async def boss(self, ctx: commands.Context) -> None:
        """Cùng đánh boss và chia thưởng theo sát thương."""
        guild = guild_of(ctx).id
        raid = await self.bot.db.get(BossRaid, guild)
        await ComponentV2Factory.send_v2(
            ctx, self.raid_view(raid, await guild_lang(self.bot, guild))
        )


async def setup(bot: Moonys) -> None:
    await bot.add_cog(Animals(bot))
