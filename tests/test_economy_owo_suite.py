from __future__ import annotations

import asyncio
import random
import unittest
from pathlib import Path
from string import Formatter
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

from bot.cogs.gambling import Table
from bot.cogs.help import CORE_CATEGORIES, can_view_command, discover_commands
from bot.config import Settings
from bot.database.models import (
    ActionCounts,
    BossRaid,
    BotSettings,
    LotteryPool,
    UserEconomy,
    UserZooData,
)
from bot.main import Moonys
from bot.services.accounts import accounts, is_give_limit_exempt
from bot.services.games import (
    hand_value,
    highlow_payout,
    mines_payout,
    slots_payout,
)
from bot.services.progression import (
    gain,
    parse_amount,
    period,
    record_event,
    refresh,
    transfer,
)
from bot.services.zoo import catch, convert, fight, fighters
from bot.ui.v2_factory import extract_v2_text
from bot.ui.views import HelpPageButton, HelpView
from bot.utils.action_gifs import FALLBACK, REACTIONS, reaction_gif
from bot.utils.discord_io import Problem, RankDenied
from bot.utils.i18n import load_locale


class RulesTests(unittest.TestCase):
    def test_amount_and_level(self):
        for raw, expected in [
            ("10,000", 10000),
            ("10K", 10000),
            ("1.5m", 1500000),
            ("half", 750000),
            ("max", 1500000),
            ("all", 1500000),
        ]:
            self.assertEqual(parse_amount(raw, 1500000), expected)
        for raw in ["1,00", "1e5", "1.2", "1.0001k", "-1", "1.5m0"]:
            with self.assertRaises(ValueError):
                parse_amount(raw)
        for xp, level in [(100, 1), (2500, 5), (10000, 10), (1000000, 100)]:
            self.assertEqual(UserEconomy(1, 1, xp=xp).level, level)

    def test_sender_receiver_caps_reset_and_exemption(self):
        now = 16 * 3600 + 3599
        a = UserEconomy(1, 1, balance=200000, xp=400)
        b = UserEconomy(1, 2)
        transfer(a, b, "25k", False, now)
        with self.assertRaises(Problem):
            transfer(a, b, "1", False, now)
        gain(b, 900)
        transfer(a, b, "25k", False, now)
        with self.assertRaises(Problem):
            transfer(a, b, "1", False, now)
        transfer(a, b, "10k", True, now)
        self.assertEqual(
            (a.daily_given_amount, b.daily_received_amount), (50000, 50000)
        )
        self.assertNotEqual(period(now)[0], period(now + 1)[0])
        transfer(a, b, "1", False, now + 1)
        self.assertEqual((a.daily_given_amount, b.daily_received_amount), (1, 1))

    def test_quest_credit_once_per_date(self):
        user = UserEconomy(1, 1)
        refresh(user, 20)
        self.assertEqual(len(set(user.quests)), 3)
        for _ in range(10):
            record_event(user, user.quests[0], 20)
        self.assertEqual(user.balance, 120)
        self.assertEqual(len(user.quest_claims), 1)
        refresh(user, 20 + 86400)
        self.assertFalse(user.quest_claims)

    def test_round_math_and_zoo(self):
        self.assertEqual(slots_payout(["🍒", "🍒", "💎"], 101), 151)
        self.assertEqual(slots_payout(["🌙"] * 3, 100), 1000)
        self.assertEqual(hand_value([1, 1, 9]), 21)
        self.assertEqual(hand_value([1, 10, 8]), 19)
        self.assertEqual(hand_value([1, 13]), 21)
        self.assertEqual(hand_value([12, 11, 1]), 21)
        self.assertEqual(highlow_payout(100, 4, 7, "up"), 180)
        self.assertEqual(highlow_payout(100, 5, 5, "equal"), 500)
        self.assertGreater(mines_payout(100, 3, 3), mines_payout(100, 3, 2))
        zoo = UserZooData(1, 1)
        catch(zoo, random.Random(2), 5, 0)
        self.assertEqual(sum(zoo.caught_history.values()), 5)
        zoo.animals = {"rabbit": 3}
        zoo.team = ["rabbit"]
        self.assertEqual(convert(zoo, "common", "all", False), 40)
        self.assertEqual(zoo.animals["rabbit"], 1)
        self.assertTrue(fight(fighters(zoo), [("fox", 1, 1)], random.Random(2))[0])

    def test_locale_format_parity(self):
        vi, en = load_locale("vi"), load_locale("en")
        self.assertEqual(vi.keys(), en.keys())

        def fields(value):
            return sorted(
                name for _, name, _, _ in Formatter().parse(value) if name is not None
            )

        for key in vi:
            self.assertEqual(fields(vi[key]), fields(en[key]), key)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def give_interaction(self, user):
        inter = MagicMock(spec=discord.Interaction)
        inter.user = user
        inter.channel = MagicMock()
        inter.message = None
        inter.response.is_done.return_value = True
        inter.edit_original_response = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_give_confirmation_single_use_and_locked_amount(self):
        await self.bot.db.save(UserEconomy(99, 101, balance=1000))
        self.guild.get_member.side_effect = lambda uid: {101: self.member, 102: self.target}.get(uid)
        self.ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        cog = self.bot.get_cog("Economy")
        await cog.give.callback(cog, self.ctx, self.target, "half")
        view = self.ctx.send.await_args.kwargs["view"]
        self.assertIn("500 MC", extract_v2_text(view))
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 1000)
        unauthorized = self.give_interaction(self.target)
        await view.decide(unauthorized, True)
        unauthorized.followup.send.assert_awaited_once()
        self.assertFalse(view.done)
        first = self.give_interaction(self.member)
        second = self.give_interaction(self.member)
        with patch("bot.ui.economy_v2.restriction", AsyncMock(return_value=None)):
            results = await asyncio.gather(view.decide(first, True), view.decide(second, True), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, Problem) for result in results), 1)
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 500)
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 102)).balance, 500)
        self.assertIn("Đã chuyển", extract_v2_text(view))
        await view.on_timeout()
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 102)).balance, 500)

    async def test_give_cancel_timeout_and_revalidation(self):
        await self.bot.db.save(UserEconomy(99, 101, balance=1000))
        self.guild.get_member.side_effect = lambda uid: {101: self.member, 102: self.target}.get(uid)
        cog = self.bot.get_cog("Economy")
        for action in ("cancel", "timeout", "insufficient", "quota"):
            await self.bot.db.save(UserEconomy(99, 101, balance=1000))
            await self.bot.db.save(UserEconomy(99, 102, balance=0))
            self.ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
            await cog.give.callback(cog, self.ctx, self.target, "all")
            view = self.ctx.send.await_args.kwargs["view"]
            if action == "timeout":
                view.message = None
                await view.on_timeout()
                self.assertIn("hết hạn", extract_v2_text(view))
            else:
                if action == "insufficient":
                    await self.bot.db.save(UserEconomy(99, 101, balance=50))
                elif action == "quota":
                    receiver = UserEconomy(99, 102, balance=0, daily_received_amount=25000)
                    from bot.services.progression import period
                    receiver.daily_limit_date = period(self.now)[0]
                    await self.bot.db.save(receiver)
                inter = self.give_interaction(self.member)
                with patch("bot.ui.economy_v2.restriction", AsyncMock(return_value=None)):
                    await view.decide(inter, action != "cancel")
                self.assertIn("Đã hủy" if action == "cancel" else "Không thể chuyển", extract_v2_text(view))
            self.assertTrue(view.done)
            self.assertEqual((await self.bot.db.get(UserEconomy, 99, 102)).balance, 0)
            self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 50 if action == "insufficient" else 1000)

    async def test_blackjack_card_images_double_and_hidden_dealer(self):
        self.member.display_name = "Silo"
        account = UserEconomy(99, 101, balance=1000)
        refresh(account, self.now)
        account.quests = ["hunt", "work", "cookie"]
        await self.bot.db.save(account)
        cog = self.bot.get_cog("Gambling")
        with patch("bot.cogs.gambling.draw_card", side_effect=[5, 6, 10, 7]):
            await cog.blackjack.callback(cog, self.ctx, "100")
        kwargs = self.ctx.send.await_args.kwargs
        view = kwargs["view"]
        self.assertEqual(kwargs["files"][0].filename, "blackjack.png")
        self.assertTrue(view.image_bytes.startswith(b"\x89PNG"))
        self.assertIn("Silo", extract_v2_text(view))
        self.assertIn("100 MC", extract_v2_text(view))
        first_image = view.image_bytes
        view.dealer[1] = 13
        view.render()
        self.assertEqual(first_image, view.image_bytes, "Hidden card must not affect the sent image")
        view.dealer[1] = 7
        interaction = MagicMock(spec=discord.Interaction)
        interaction.user = self.member
        interaction.client = self.bot
        interaction.response.defer = AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.edit_original_response = AsyncMock()
        with patch("bot.cogs.gambling.restriction", AsyncMock(return_value=None)), patch(
            "bot.cogs.gambling.draw_card", return_value=10
        ):
            await view.play(interaction, "double")
        self.assertTrue(view.done)
        self.assertEqual(view.game.wager, 200)
        self.assertEqual(view.credit, 400)
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 1200)
        self.assertNotEqual(first_image, view.image_bytes)
        edit = interaction.edit_original_response.await_args.kwargs
        self.assertEqual(edit["attachments"][0].fp.getvalue(), view.image_bytes)
        self.assertTrue(all(item.disabled for item in view.walk_children() if isinstance(item, discord.ui.Button)))
        self.assertIn("200 MC", extract_v2_text(view))
        await view.play(interaction, "stand")
        await view.on_timeout()
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 1200)

    async def test_blackjack_timeout_reveals_and_disables_controls(self):
        await self.bot.db.save(UserEconomy(99, 101, balance=500))
        game = await self.bot.ledger.games.begin(99, 101, "100")
        with patch("bot.cogs.gambling.draw_card", side_effect=[4, 10, 7, 9]):
            view = Table(self.bot.ledger, game, "blackjack", "vi", 3, "Silo")
        original = view.image_bytes
        view.message = MagicMock(spec=discord.Message)
        view.message.edit = AsyncMock()
        await view.on_timeout()
        self.assertNotEqual(original, view.image_bytes)
        self.assertIn("Hết giờ", extract_v2_text(view))
        self.assertEqual(view.message.edit.await_args.kwargs["attachments"][0].filename, "blackjack.png")
        self.assertNotIn(101, self.bot.ledger.games.active_game_users)
        self.assertTrue(all(item.disabled for item in view.walk_children() if isinstance(item, discord.ui.Button)))

    async def test_help_all_commands_reachable_and_group_lookup(self):
        cog = self.bot.get_cog("Help")
        visible = discover_commands(self.bot)
        for lang in ("vi", "en"):
            for spec in CORE_CATEGORIES:
                page = cog._render_category(spec, visible, lang)
                render = AsyncMock(return_value=page)
                view = HelpView(101, [(spec.key, spec.key, "")], render,
                                initial=spec.key, initial_page=page, lang=lang)
                chunks = []
                while True:
                    chunks.append(extract_v2_text(view))
                    self.assertLessEqual(len(chunks[-1]), 3800)
                    self.assertLessEqual(view.total_children_count, 40)
                    nxt = next((item for item in view.walk_children()
                                if isinstance(item, HelpPageButton) and item.step == 1), None)
                    if nxt is None or nxt.disabled:
                        break
                    denied = MagicMock(spec=discord.Interaction)
                    denied.user = self.target
                    with self.assertRaises(Problem):
                        await nxt.callback(denied)
                    interaction = MagicMock(spec=discord.Interaction)
                    interaction.user = self.member
                    interaction.response.is_done.return_value = False
                    interaction.response.edit_message = AsyncMock()
                    await nxt.callback(interaction)
                combined = "\n".join(chunks)
                for info in visible.values():
                    if info.cog_name in spec.cogs:
                        self.assertIn(info.slash_name or info.name, combined)

        self.ctx.command = self.bot.get_command("help")
        self.ctx.view = StringView("admin set-exp")
        self.ctx.message.attachments = []
        await self.ctx.command._parse_arguments(self.ctx)
        self.assertEqual(self.ctx.kwargs["command_name"], "admin set-exp")
        await cog.help_command.callback(cog, self.ctx, command_name="/action hug")
        self.assertIn("/action hug", extract_v2_text(self.ctx.send.await_args.kwargs["view"]))
        interaction = MagicMock(spec=discord.Interaction)
        interaction.user = self.member
        choices = await cog.help_autocomplete(interaction, "mhug")
        self.assertEqual([(item.name, item.value) for item in choices], [("/action hug", "hug")])

    async def asyncSetUp(self):
        self.bot = Moonys(
            Settings("offline", "m!", "", "test", Path(":memory:"), None, owner_id=1234)
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)
        self.now = 2_000_000_000
        self.bot.ledger.clock = lambda: self.now
        self.guild = MagicMock(spec=discord.Guild, id=99, owner_id=909)
        self.guild.get_channel.return_value = None
        self.member = self.user(101)
        self.target = self.user(102)
        self.ctx = MagicMock(spec=commands.Context)
        self.ctx.guild, self.ctx.author, self.ctx.bot = (
            self.guild,
            self.member,
            self.bot,
        )
        self.ctx.message = MagicMock(spec=discord.Message)
        self.ctx.interaction = None
        self.ctx.send = AsyncMock()

    def user(self, uid):
        member = MagicMock(spec=discord.Member, id=uid, bot=False, mention=f"<@{uid}>")
        member.guild = self.guild
        member.guild_permissions = discord.Permissions.none()
        return member

    async def test_aliases_payloads_and_real_prefix_conversion(self):
        for key, name in {
            "h": "help",
            "b": "bal",
            "k": "kick",
            "d": "daily",
            "w": "work",
            "s": "shop",
            "si": "serverinfo",
            "ar": "autores",
            "afk": "afk",
            "cf": "coinflip",
            "sl": "slots",
            "lb": "lootbox",
            "pay": "give",
        }.items():
            self.assertEqual(self.bot.get_command(key).name, name)
        app = self.bot.tree.get_command("action")
        self.assertEqual(set(REACTIONS), {cmd.name for cmd in app.commands})
        self.assertEqual(len(REACTIONS), 22)
        for key in REACTIONS:
            self.assertEqual(
                self.bot.get_command(key).app_command.qualified_name, f"action {key}"
            )
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        self.assertEqual(discover_commands(self.bot)["hug"].slash_name, "action hug")
        self.guild.get_member.return_value = self.target
        for prefix in ["m!", "m"]:
            for command, arguments in [
                ("bank", "deposit 10k"),
                ("setbal", "<@123456789012345678> set 10k"),
                ("give", "<@123456789012345678> half"),
            ]:
                ctx = self.ctx
                ctx.command = self.bot.get_command(command)
                ctx.prefix = prefix
                ctx.current_parameter = None
                ctx.view = StringView(arguments)
                ctx.message.attachments = []
                await ctx.command._parse_arguments(ctx)
                self.assertEqual(ctx.args[-1], arguments.split()[-1])

    async def test_authority_and_admin_edits(self):
        admin = self.bot.get_cog("Admin")
        self.assertFalse(await is_give_limit_exempt(self.bot, self.member))
        with self.assertRaises(RankDenied):
            await admin.edit_profile(self.ctx, self.target, "xp", "set", "100")
        await self.bot.db.save(BotSettings(0, bot_admin_ids=[101]))
        self.assertTrue(await is_give_limit_exempt(self.bot, self.member))
        with self.assertRaises(RankDenied):
            await admin.manage_admins(self.ctx, "add", self.target)
        await admin.edit_profile(self.ctx, self.target, "level", "set", "5")
        await admin.edit_profile(self.ctx, self.target, "xp", "remove", "900")
        row = await self.bot.db.get(UserEconomy, 99, 102)
        self.assertEqual((row.level, row.xp), (4, 1600))
        info = discover_commands(self.bot)
        for name in ["admin", "admin set-exp"]:
            self.assertFalse(await can_view_command(self.bot, info[name], self.target))
            self.assertTrue(await can_view_command(self.bot, info[name], self.member))
        self.ctx.author = self.user(1234)
        await admin.manage_admins(self.ctx, "add", self.target)
        self.assertIn(102, (await self.bot.db.get(BotSettings, 0)).bot_admin_ids)
        self.assertTrue(await is_give_limit_exempt(self.bot, self.user(909)))
        ordinary = self.user(900)
        ordinary.guild_permissions = discord.Permissions(administrator=True)
        self.assertTrue(await is_give_limit_exempt(self.bot, ordinary))

    async def test_double_spend_and_round_settlement(self):
        db = self.bot.db
        await db.save(UserEconomy(99, 101, balance=100))

        async def send(uid):
            return await accounts(
                db, 99, (101, uid), lambda a, b: transfer(a, b, "100", False, self.now)
            )

        results = await asyncio.gather(send(102), send(103), return_exceptions=True)
        self.assertEqual(sum(isinstance(r, Problem) for r in results), 1)
        self.assertEqual((await db.get(UserEconomy, 99, 101)).wallet, 0)
        await db.save(UserEconomy(99, 101, balance=200))
        games = self.bot.ledger.games
        game = await games.begin(99, 101, "half")
        self.assertEqual((await db.get(UserEconomy, 99, 101)).balance, 100)
        with self.assertRaises(Problem):
            await games.begin(99, 101, "50")
        await games.double(game)
        await asyncio.gather(games.finish(game, 400), games.finish(game, 400))
        self.assertEqual((await db.get(UserEconomy, 99, 101)).balance, 400)
        self.assertFalse(games.active_game_users)

    async def test_interactive_grid_timeout_and_lottery_draw(self):
        await self.bot.db.save(UserEconomy(99, 101, balance=200))
        ledger = self.bot.ledger
        game = await ledger.games.begin(99, 101, "100")
        view = Table(ledger, game, "mines", "vi", 3)
        self.assertEqual([len(row.children) for row in view.rows()], [4, 4, 4, 4, 1])
        await view.on_timeout()
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 100)
        self.assertNotIn(101, ledger.games.active_game_users)
        cog = self.bot.get_cog("Gambling")
        self.now += 10
        await cog.lottery.callback(cog, self.ctx, "all")
        pool = await self.bot.db.get(LotteryPool, 99)
        self.assertEqual(pool.entries, {"101": 100})
        after_entry = (await self.bot.db.get(UserEconomy, 99, 101)).balance
        self.now = pool.closes
        await cog.draw_lotteries()
        await cog.draw_lotteries()
        self.assertEqual(
            (await self.bot.db.get(UserEconomy, 99, 101)).balance, after_entry + 100
        )
        self.assertEqual((await self.bot.db.get(LotteryPool, 99)).last_winner, 101)

    async def test_all_wager_debits_cap_and_lottery_remaining_allowance(self):
        account = UserEconomy(99, 101, balance=1000000, bank=500000)
        refresh(account, self.now)
        account.quests = ["hunt", "work", "cookie"]
        await self.bot.db.save(account)
        games = self.bot.ledger.games
        game = await games.begin(99, 101, "all")
        wallet = await self.bot.db.get(UserEconomy, 99, 101)
        self.assertEqual((game.wager, wallet.balance, wallet.bank), (250000, 750000, 500000))
        await games.finish(game, 0, played=False)
        cog = self.bot.get_cog("Gambling")
        await cog.lottery.callback(cog, self.ctx, "100k")
        before = (await self.bot.db.get(UserEconomy, 99, 101)).balance
        await cog.lottery.callback(cog, self.ctx, "all")
        self.assertEqual((await self.bot.db.get(LotteryPool, 99)).entries, {"101": 250000})
        after = (await self.bot.db.get(UserEconomy, 99, 101)).balance
        self.assertEqual(before - after, 150000)
        with self.assertRaises(Problem):
            await cog.lottery.callback(cog, self.ctx, "all")
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, after)

    async def test_boss_shared_payout_and_replay(self):
        await self.bot.db.save(BossRaid(99, hp=1, damage={"102": 999}))
        await self.bot.db.save(
            UserZooData(99, 101, animals={"rabbit": 1}, team=["rabbit"])
        )
        animals = self.bot.get_cog("Animals")
        await animals.strike(99, 101, 1)
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 102)).balance, 999)
        with self.assertRaises(Problem):
            await animals.strike(99, 101, 1)

    async def test_action_offline_fallback_and_pair_count(self):
        session = MagicMock()
        session.get.side_effect = TimeoutError()
        cog = self.bot.get_cog("Actions")
        for key in REACTIONS:
            self.assertEqual(await reaction_gif(session, key), FALLBACK[key])
        with patch(
            "bot.cogs.actions.reaction_gif", AsyncMock(return_value=FALLBACK["hug"])
        ):
            view = await cog.make_view(99, self.member, self.target, "hug")
            self.assertEqual(view.author_id, self.target.id)
            self.assertEqual(view.timeout, 60)
            with self.assertRaises(Problem):
                await cog.make_view(99, self.member, self.target, "hug")
            reverse = await cog.make_view(
                99, self.target, self.member, "hug", reply=False
            )
            self.assertFalse(
                any(isinstance(c, discord.ui.Button) for c in reverse.walk_children())
            )
        self.assertEqual(
            (await self.bot.db.get(ActionCounts, 99, 101)).counts, {"102:hug": 1}
        )

    async def test_animated_wagers_and_natural_blackjack(self):
        db, ledger = self.bot.db, self.bot.ledger
        wallet = UserEconomy(99, 101, balance=1000)
        refresh(wallet, self.now)
        wallet.quests = ["hunt", "battle", "cookie"]
        await db.save(wallet)
        msg = MagicMock(spec=discord.Message)
        msg.edit = AsyncMock()
        self.ctx.send.return_value = msg
        gambling = self.bot.get_cog("Gambling")
        economy = self.bot.get_cog("Economy")

        async def balance():
            return (await db.get(UserEconomy, 99, 101)).balance

        with patch("bot.cogs.gambling.asyncio.sleep", AsyncMock()):
            with patch.object(ledger.random, "sample", return_value=[2, 1, 3, 4]):
                await gambling.snailgarden.callback(gambling, self.ctx, "100", 2)
            self.assertEqual(await balance(), 1250)
            self.assertEqual(msg.edit.await_count, 4)
            self.now += 6
            with patch.object(ledger.random, "choices", return_value=["🌙"] * 3):
                await gambling.slots.callback(gambling, self.ctx, "100")
            self.assertEqual(await balance(), 2150)
            self.now += 6
            with patch.object(ledger.random, "choice", return_value="heads"):
                await economy.coinflip.callback(economy, self.ctx, "100", "ngua")
            self.assertEqual(await balance(), 2250)
        self.now += 6
        with patch("bot.cogs.gambling.draw_card", side_effect=[1, 10, 4, 5]):
            await gambling.blackjack.callback(gambling, self.ctx, "100")
        self.assertEqual(await balance(), 2400)
        self.assertFalse(ledger.games.active_game_users)

    async def test_chat_xp_cooldown_and_command_exclusion(self):
        from bot.config import ALLOWED_GUILD_ID

        message = MagicMock(spec=discord.Message)
        message.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID)
        message.author = self.member
        message.channel = MagicMock(id=12)
        message.content = "mình đang trò chuyện"
        with (
            patch.object(self.bot, "get_prefix", AsyncMock(return_value=("m!", "m"))),
            patch.object(
                self.bot, "get_context", AsyncMock(return_value=MagicMock(valid=False))
            ),
        ):
            await self.bot.on_message(message)
            await self.bot.on_message(message)
            row = await self.bot.db.get(UserEconomy, ALLOWED_GUILD_ID, 101)
            self.assertTrue(15 <= row.xp <= 25)
            self.now += 60
            message.content = "m!test"
            await self.bot.on_message(message)
            self.assertEqual(
                (await self.bot.db.get(UserEconomy, ALLOWED_GUILD_ID, 101)).xp, row.xp
            )
            message.content = "xin chào"
            await self.bot.on_message(message)
            self.assertGreater(
                (await self.bot.db.get(UserEconomy, ALLOWED_GUILD_ID, 101)).xp, row.xp
            )

    async def test_autohunt_claim_and_equipment(self):
        animals = self.bot.get_cog("Animals")
        await self.bot.db.save(UserEconomy(99, 101, balance=100))
        await self.bot.db.save(
            UserZooData(99, 101, animals={"rabbit": 2}, essence=5, weapon_crates=1)
        )
        await animals.team.callback(animals, self.ctx, "add", "rabbit")
        await animals.crate.callback(animals, self.ctx, "1")
        await animals.equip.callback(animals, self.ctx, "1", 1)
        with self.assertRaises(Problem):
            await animals.dismantle.callback(animals, self.ctx, "1")
        await animals.autohunt.callback(animals, self.ctx, 2)
        self.assertEqual((await self.bot.db.get(UserEconomy, 99, 101)).balance, 84)
        await animals.autohunt.callback(animals, self.ctx, None)
        self.now += 120
        await animals.autohunt.callback(animals, self.ctx, None)
        await animals.autohunt.callback(animals, self.ctx, None)
        zoo = await self.bot.db.get(UserZooData, 99, 101)
        self.assertEqual(
            (zoo.essence, zoo.autohunt_ready, sum(zoo.caught_history.values())),
            (3, 0, 2),
        )
