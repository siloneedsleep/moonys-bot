from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import certifi

from bot.config import Settings
from bot.database.adapter import (
    MongoRepository,
    Transaction,
    _mongo_client_kwargs,
    open_repository,
)
from bot.database.models import (
    AutoResponderRule,
    BirthdayConfig,
    CoupleData,
    GiveawayData,
    GiveawayTemplateConfig,
    GuildConfig,
    ServerBackupSnapshot,
    ServerFrameBackup,
    UserBirthday,
    UserEconomy,
)
from bot.services.ledger import Ledger
from bot.utils.discord_io import Problem


class LedgerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(
            "offline",
            "!",
            os.getenv("MOONYS_TEST_MONGO_URI", ""),
            f"moonys_test_{uuid4().hex}",
            Path(self.temp.name, "moonys.sqlite3"),
            None,
        )
        self.repo = await open_repository(self.settings)
        self.now = 1_800_000_000
        self.ledger = Ledger(self.repo, lambda: self.now)

    async def asyncTearDown(self) -> None:
        if isinstance(self.repo, MongoRepository):
            await self.repo.client.drop_database(self.settings.database)
        await self.repo.close()

    async def seed(self, user: int, balance: int) -> None:
        await self.repo.save(UserEconomy(1, user, balance=balance))

    async def test_atomic_claim_streak_and_isolation(self) -> None:
        claims = await asyncio.gather(
            *(self.ledger.earn(1, 11, "daily") for _ in range(12)),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(x, str) for x in claims), 1)
        self.assertTrue(all(isinstance(x, (str, Problem)) for x in claims))
        self.now += 86400
        await self.ledger.earn(1, 11, "daily")
        self.now += 2 * 86400
        await self.ledger.earn(1, 11, "daily")
        wallet = await self.repo.get(UserEconomy, 1, 11)
        self.assertEqual((wallet.balance, wallet.streak), (310, 1))
        self.assertEqual((await self.repo.get(UserEconomy, 2, 11)).balance, 0)

    async def test_simultaneous_proposals_bank_and_divorce(self) -> None:
        await self.seed(11, 2000)
        await self.ledger.buy(1, 11, "ring")
        proposals = await asyncio.gather(
            self.ledger.marry(1, 11, 22, 123),
            self.ledger.marry(1, 11, 33, 456),
            return_exceptions=True,
        )
        winner = next(x for x in proposals if isinstance(x, CoupleData))
        self.assertEqual(sum(isinstance(x, Problem) for x in proposals), 1)
        partner = winner.partners[1]
        await self.ledger.household(1, 11, "deposit", 1001)
        withdrawals = await asyncio.gather(
            *(self.ledger.household(1, partner, "withdraw", 800) for _ in range(2)),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(x, str) for x in withdrawals), 1)
        self.assertEqual(sum(isinstance(x, Problem) for x in withdrawals), 1)
        with self.assertRaises(Problem):
            await self.ledger.household(1, 11, "divorce", expected=987)
        await self.ledger.household(1, 11, "divorce", expected=winner.id)
        wallets = [await self.repo.get(UserEconomy, 1, k) for k in winner.partners]
        self.assertTrue(all(w.couple == 0 for w in wallets))
        self.assertEqual(sum(w.balance for w in wallets), 1500 - 41)
        self.assertIsNone(await self.repo.find(CoupleData, 1, winner.id))

    async def test_shared_bonus_love_streak_and_persistence(self) -> None:
        await self.seed(11, 1500)
        await self.ledger.buy(1, 11, "ring")
        await self.ledger.marry(1, 11, 22, 777)
        await self.ledger.household(1, 11, "deposit", 500)
        await self.ledger.household(1, 22, "upgrade")
        await self.ledger.household(1, 11, "love")
        with self.assertRaises(Problem):
            await self.ledger.household(1, 22, "love")
        await self.ledger.earn(1, 22, "daily")
        self.assertEqual((await self.repo.get(UserEconomy, 1, 22)).balance, 105)
        self.now += 86400
        await self.ledger.household(1, 22, "love")
        self.assertIn("21", await self.ledger.ranking(1, True))
        await self.repo.configure(1, language="en")
        self.assertIn("21 love", await self.ledger.ranking(1, True))
        await self.repo.close()
        self.repo = await open_repository(self.settings)
        self.assertEqual((await self.repo.get(CoupleData, 1, 777)).tier, 1)
        self.assertEqual((await self.repo.config(1)).language, "en")

    async def test_rollback_and_config_merge(self) -> None:
        async def abort(tx: Transaction) -> None:
            await tx.put(UserEconomy(1, 98, balance=90))
            raise Problem("abort")

        with self.assertRaises(Problem):
            await self.repo.run(abort)
        self.assertIsNone(await self.repo.find(UserEconomy, 1, 98))
        await asyncio.gather(
            self.repo.configure(1, logs=22), self.repo.configure(1, alerts=33)
        )
        self.assertEqual(await self.repo.config(1), await self.repo.get(GuildConfig, 1))
        self.assertEqual((await self.repo.config(1)).logs, 22)

    async def test_shield_color_and_durable_cooldowns(self) -> None:
        await self.repo.configure(1, language="en")
        await self.seed(11, 2500)
        await self.seed(22, 1500)
        await self.ledger.buy(1, 22, "shield")
        self.assertIn("blocked", await self.ledger.rob(1, 11, 22))
        with self.assertRaises(Problem):
            await self.ledger.rob(1, 11, 22)
        await self.ledger.buy(1, 11, "color")
        await self.ledger.buy(1, 11, "color")
        self.assertEqual((await self.repo.get(UserEconomy, 1, 11)).balance, 1000)
        await self.ledger.flip(1, 11, 10, "heads")
        with self.assertRaises(Problem):
            await self.ledger.flip(1, 11, 10, "tails")
        await self.ledger.earn(1, 11, "hunt")
        with self.assertRaises(Problem):
            await self.ledger.earn(1, 11, "hunt")

    async def test_giveaway_due_query_and_restart_persistence(self) -> None:
        await self.repo.save(
            GiveawayData(1, 1001, prize="Due first", ends_at=100, status="active")
        )
        await self.repo.save(
            GiveawayData(2, 1002, prize="Due second", ends_at=150, status="active")
        )
        await self.repo.save(
            GiveawayData(1, 1003, prize="Future", ends_at=500, status="active")
        )
        await self.repo.save(
            GiveawayData(1, 1004, prize="Already ended", ends_at=50, status="ended")
        )
        await self.repo.close()
        self.repo = await open_repository(self.settings)
        due = await self.repo.due(GiveawayData, 200)
        self.assertEqual([row["id"] for row in due], [1001, 1002])

    def test_mongo_client_tls_ca_selection(self) -> None:
        srv = _mongo_client_kwargs("mongodb+srv://u:p@cluster.mongodb.net/moonys")
        self.assertEqual(srv["tlsCAFile"], certifi.where())
        local = _mongo_client_kwargs("mongodb://127.0.0.1:27017/?replicaSet=rs0")
        self.assertNotIn("tlsCAFile", local)
        explicit = _mongo_client_kwargs("mongodb://host:27017/?tls=true")
        self.assertEqual(explicit["tlsCAFile"], certifi.where())
        custom = _mongo_client_kwargs(
            "mongodb+srv://u:p@cluster.mongodb.net/?tlsCAFile=/etc/ssl/custom.pem"
        )
        self.assertNotIn("tlsCAFile", custom)

    async def test_bot_presence_persistence_across_restart(self) -> None:
        await self.repo.save_presence(
            status="dnd",
            activity_type="streaming",
            activity_text="Live on {servers}",
            stream_url="https://twitch.tv/moonys",
            rotate_enabled=True,
            rotate_list=["A", "B"],
            rotate_interval=45,
        )
        await self.repo.close()
        self.repo = await open_repository(self.settings)
        loaded = await self.repo.presence()
        self.assertEqual(loaded.status, "dnd")
        self.assertEqual(loaded.activity_type, "streaming")
        self.assertEqual(loaded.activity_text, "Live on {servers}")
        self.assertEqual(loaded.stream_url, "https://twitch.tv/moonys")
        self.assertTrue(loaded.rotate_enabled)
        self.assertEqual(loaded.rotate_list, ["A", "B"])
        self.assertEqual(loaded.rotate_interval, 45)

    async def test_giveaway_template_persistence_across_restart(self) -> None:
        defaults = GiveawayTemplateConfig()
        self.assertEqual(
            defaults.outside_text_active, "🎉 **Giveaway đang diễn ra** 🎉"
        )
        self.assertEqual(defaults.outside_text_ended, "🎊 **Giveaway đã kết thúc** 🎊")
        self.assertEqual(defaults.title_active, "✨ Giveaway bắt đầu ✨")
        self.assertEqual(defaults.title_ended, "✨ Giveaway đã kết thúc ✨")
        self.assertEqual(defaults.host_line, "🔹 **Tổ chức bởi:** {host}")
        self.assertEqual(defaults.ends_line, "🔹 **Kết thúc:** {time}")
        self.assertEqual(defaults.ended_status_text, "`Đã kết thúc`")
        self.assertEqual(defaults.entrants_line, "🔹 **Người tham gia:** {count}")
        self.assertEqual(defaults.winners_line, "🔹 **Người chiến thắng:** {winners}")
        self.assertEqual(defaults.footer_template, "Ꮺ ָ࣪ ˖ {winners_count} người thắng")
        self.assertEqual(defaults.join_button_label, "Tham gia")
        self.assertEqual(defaults.list_button_label, "Danh sách")

        custom_tpl = GiveawayTemplateConfig(
            outside_text_active="✨ **Moonys GA Live** ✨",
            outside_text_ended="🌙 **Moonys GA Ended** 🌙",
            embed_color="#C8B6FF",
            title_active="✨ Giveaway started ✨",
            title_ended="✨ Giveaway ended ✨",
            prize_template="✶⋆.° {prize} ɞ ┼ .₊",
            host_line="🌸 **Host:** {host}",
            ends_line="⏳ **Ends:** {time}",
            ended_status_text="`Ended`",
            entrants_line="🎟️ **Entrants:** **{count}**",
            winners_line="👑 **Winners:** {winners}",
            requirements_line="🔒 **Req:** {req}",
            banner_url="https://cdn.example.com/banner.gif",
            thumbnail_url="https://cdn.example.com/thumb.png",
            footer_template="{winners_count} winners • Moonys",
            footer_icon_url="https://cdn.example.com/icon.png",
            join_button_emoji="<:flower:123456789012345678>",
            join_button_label="Tham Gia",
            list_button_emoji="<a:list:987654321098765432>",
            list_button_label="Danh Sách",
            customized=True,
        )
        await self.repo.configure(77, giveaway_template=custom_tpl)
        await self.repo.close()
        self.repo = await open_repository(self.settings)

        loaded = await self.repo.config(77)
        self.assertIsInstance(loaded.giveaway_template, GiveawayTemplateConfig)
        self.assertEqual(loaded.giveaway_template, custom_tpl)

        coerced = GuildConfig(
            88,
            giveaway_template={  # type: ignore[arg-type]
                "embed_color": "#ABCDEF",
                "customized": True,
                "unknown_future_field": "ignored",
            },
        )
        self.assertIsInstance(coerced.giveaway_template, GiveawayTemplateConfig)
        self.assertEqual(coerced.giveaway_template.embed_color, "#ABCDEF")
        self.assertTrue(coerced.giveaway_template.customized)

    async def test_zero_trust_config_and_server_backup_persistence(self) -> None:
        await self.repo.configure(
            91,
            whitelisted_user_ids=[111, 222, 111],
            trusted_bot_ids=[333, 333],
            event_manager_role_ids=[444, 555, 444],
            event_manager_user_ids=[666, 666],
            anti_nuke_punishment="ban",
        )
        snap = ServerBackupSnapshot(
            guild_id=91,
            id=0,
            created_at=1_800_000_123,
            guild_name="Fortress",
            roles=[
                {
                    "id": 10,
                    "name": "VIP",
                    "color": 0xFF00AA,
                    "permissions": 0,
                    "hoist": True,
                    "mentionable": False,
                    "position": 1,
                }
            ],
            categories=[{"id": 20, "name": "General", "position": 0, "overwrites": []}],
            channels=[
                {
                    "id": 30,
                    "name": "lobby",
                    "type": "text",
                    "topic": "Welcome",
                    "position": 0,
                    "category_name": "General",
                    "nsfw": False,
                    "slowmode_delay": 5,
                    "bitrate": None,
                    "user_limit": None,
                    "overwrites": [],
                }
            ],
        )
        await self.repo.save(snap)
        await self.repo.close()
        self.repo = await open_repository(self.settings)

        cfg = await self.repo.config(91)
        self.assertEqual(cfg.whitelisted_user_ids, [111, 222])
        self.assertEqual(cfg.trusted_bot_ids, [333])
        self.assertEqual(cfg.event_manager_role_ids, [444, 555])
        self.assertEqual(cfg.event_manager_user_ids, [666])
        self.assertEqual(cfg.anti_nuke_punishment, "ban")
        self.assertEqual(
            GuildConfig(92, anti_nuke_punishment="invalid").anti_nuke_punishment,
            "strip",
        )  # type: ignore[arg-type]

        loaded_snap = await self.repo.find(ServerBackupSnapshot, 91, 0)
        self.assertIsNotNone(loaded_snap)
        self.assertEqual(loaded_snap.guild_name, "Fortress")
        self.assertEqual(loaded_snap.roles[0]["name"], "VIP")
        self.assertEqual(loaded_snap.channels[0]["category_name"], "General")

    async def test_greeter_config_persistence_across_restart(self) -> None:
        from bot.database.models import GreeterConfig

        greeter = GreeterConfig(
            welcome_1_enabled=True,
            welcome_1_channel_id=301,
            welcome_1_use_embed=True,
            welcome_1_banner_url="https://cdn.example.com/w1.gif",
            welcome_1_thumbnail_mode="server",
            welcome_1_footer="{server} • Xin chào!",
            welcome_2_enabled=True,
            welcome_2_channel_id=302,
            welcome_2_use_embed=False,
            auto_role_ids=[501, 502, 501],
            goodbye_enabled=True,
            goodbye_channel_id=303,
            goodbye_color="#FF8FA3",
            goodbye_thumbnail_mode="none",
        )
        await self.repo.configure(95, greeter=greeter)
        await self.repo.close()
        self.repo = await open_repository(self.settings)

        reloaded = await self.repo.config(95)
        self.assertIsInstance(reloaded.greeter, GreeterConfig)
        self.assertTrue(reloaded.greeter.welcome_1_enabled)
        self.assertEqual(reloaded.greeter.welcome_1_channel_id, 301)
        self.assertEqual(
            reloaded.greeter.welcome_1_banner_url, "https://cdn.example.com/w1.gif"
        )
        self.assertEqual(reloaded.greeter.welcome_1_thumbnail_mode, "server")
        self.assertEqual(reloaded.greeter.welcome_1_footer, "{server} • Xin chào!")
        self.assertTrue(reloaded.greeter.welcome_2_enabled)
        self.assertEqual(reloaded.greeter.welcome_2_channel_id, 302)
        self.assertFalse(reloaded.greeter.welcome_2_use_embed)
        self.assertEqual(reloaded.greeter.auto_role_ids, [501, 502])
        self.assertTrue(reloaded.greeter.goodbye_enabled)
        self.assertEqual(reloaded.greeter.goodbye_channel_id, 303)
        self.assertEqual(reloaded.greeter.goodbye_thumbnail_mode, "none")

    async def test_afk_warnings_setbal_and_giveaway_presets_persistence_across_restart(
        self,
    ) -> None:
        from bot.database.models import (
            GiveawayTemplateConfig,
            UserAFKData,
            UserEconomy,
            UserWarning,
            UserWarningsRecord,
        )

        afk = UserAFKData(
            guild_id=96,
            id=401,
            user_id=401,
            reason="Đi học",
            since_ts=1_750_000_000,
            mentions=[
                {
                    "author_id": 402,
                    "channel_id": 201,
                    "jump_url": "https://discord.com/channels/96/201/1",
                    "snippet": "nhớ làm bài",
                    "ts": 1_750_000_050,
                }
            ],
        )
        await self.repo.save(afk)

        warns = UserWarningsRecord(
            guild_id=96,
            id=402,
            warnings=[
                UserWarning(
                    warn_id="W-ABC123",
                    moderator_id=99,
                    reason="Spam",
                    created_at=1_750_000_100,
                )
            ],
        )
        await self.repo.save(warns)

        prev, delta, new_bal = await self.ledger.adjust_balance(96, 403, "set", 2500)
        self.assertEqual((prev, delta, new_bal), (0, 2500, 2500))
        self.assertEqual(
            await self.ledger.adjust_balance(96, 403, "add", 500), (2500, 500, 3000)
        )
        self.assertEqual(
            await self.ledger.adjust_balance(96, 403, "remove", 9999), (3000, -3000, 0)
        )
        await self.ledger.adjust_balance(96, 403, "set", 777)

        cfg = await self.repo.config(96)
        presets = dict(cfg.giveaway_presets)
        presets["tet"] = GiveawayTemplateConfig(
            outside_text_active="🧧 **LÌ XÌ TẾT** 🧧",
            embed_color="#E63946",
            customized=True,
        )
        await self.repo.configure(
            96,
            giveaway_presets=presets,
            active_giveaway_preset="tet",
            voice_stay_enabled=True,
            voice_stay_channel_id=777,
            voice_stay_mute=False,
            voice_stay_deaf=True,
        )

        await self.repo.close()
        self.repo = await open_repository(self.settings)

        reloaded_afk = await self.repo.find(UserAFKData, 96, 401)
        self.assertIsNotNone(reloaded_afk)
        self.assertEqual(reloaded_afk.reason, "Đi học")
        self.assertEqual(reloaded_afk.mentions[0]["snippet"], "nhớ làm bài")

        reloaded_warns = await self.repo.find(UserWarningsRecord, 96, 402)
        self.assertIsNotNone(reloaded_warns)
        self.assertEqual(len(reloaded_warns.warnings), 1)
        self.assertEqual(reloaded_warns.warnings[0].warn_id, "W-ABC123")

        reloaded_wallet = await self.repo.get(UserEconomy, 96, 403)
        self.assertEqual(reloaded_wallet.balance, 777)

        reloaded_cfg = await self.repo.config(96)
        self.assertEqual(reloaded_cfg.active_giveaway_preset, "tet")
        self.assertIn("tet", reloaded_cfg.giveaway_presets)
        self.assertEqual(reloaded_cfg.giveaway_presets["tet"].embed_color, "#E63946")
        self.assertTrue(reloaded_cfg.voice_stay_enabled)
        self.assertEqual(reloaded_cfg.voice_stay_channel_id, 777)
        self.assertFalse(reloaded_cfg.voice_stay_mute)
        self.assertTrue(reloaded_cfg.voice_stay_deaf)

    async def test_autoresponder_rules_persistence_and_crud_across_restart(
        self,
    ) -> None:
        rule_a = AutoResponderRule(
            rule_id="aa11bb",
            guild_id=97,
            trigger="xin chào",
            match_mode="contains",
            response_text="Chào {user} đến với {server}! <:moon:123456789012345678>",
            use_embed=False,
            reply_to_message=True,
            delete_trigger=False,
            cooldown_seconds=5,
            allowed_channel_ids=[201, 202],
            enabled=True,
        )
        rule_b = AutoResponderRule(
            rule_id="cc22dd",
            guild_id=97,
            trigger=r"^(help|hỗ trợ)\b",
            match_mode="regex",
            response_text="Liên hệ staff tại {channel}\nTổng TV: {member_count}",
            use_embed=True,
            embed_title="Hỗ trợ {server}",
            embed_color="#FF73FA",
            embed_image_url="https://cdn.example.com/help.gif",
            reply_to_message=False,
            delete_trigger=True,
            cooldown_seconds=12,
            allowed_channel_ids=[],
            enabled=False,
        )
        await self.repo.save_autoresponder_rule(rule_a)
        await self.repo.save_autoresponder_rule(rule_b)

        # Updating rule_a preserves priority ordering (rule_a stays before rule_b)
        rule_a_updated = AutoResponderRule(
            rule_id="aa11bb",
            guild_id=97,
            trigger="chào mọi người",
            match_mode="startswith",
            response_text="Hello {username}!",
            cooldown_seconds=8,
            allowed_channel_ids=[201],
            enabled=True,
        )
        await self.repo.save_autoresponder_rule(rule_a_updated)

        await self.repo.close()
        self.repo = await open_repository(self.settings)

        reloaded = await self.repo.autoresponder_rules(97)
        self.assertEqual([r.rule_id for r in reloaded], ["aa11bb", "cc22dd"])
        self.assertEqual(reloaded[0].trigger, "chào mọi người")
        self.assertEqual(reloaded[0].match_mode, "startswith")
        self.assertEqual(reloaded[0].cooldown_seconds, 8)
        self.assertEqual(reloaded[0].allowed_channel_ids, [201])
        self.assertTrue(reloaded[1].use_embed)
        self.assertEqual(reloaded[1].embed_title, "Hỗ trợ {server}")
        self.assertEqual(reloaded[1].embed_color, "#FF73FA")
        self.assertEqual(
            reloaded[1].embed_image_url, "https://cdn.example.com/help.gif"
        )
        self.assertTrue(reloaded[1].delete_trigger)
        self.assertFalse(reloaded[1].enabled)

        deleted, remaining = await self.repo.delete_autoresponder_rule(97, "aa11bb")
        self.assertTrue(deleted)
        self.assertEqual([r.rule_id for r in remaining], ["cc22dd"])
        deleted_again, _ = await self.repo.delete_autoresponder_rule(97, "aa11bb")
        self.assertFalse(deleted_again)

    async def test_security_exempt_channel_ids_and_claim_setup_persistence(
        self,
    ) -> None:
        coerced = GuildConfig(
            98,
            security_exempt_channel_ids=[201, "202", 201, -5, "bad", 300],  # type: ignore[list-item]
        )
        self.assertEqual(coerced.security_exempt_channel_ids, [201, 202, 300])

        claimed = await self.repo.claim_security_setup(
            98, 102, exempt_channel_ids=[300, 201, 300]
        )
        self.assertTrue(claimed)
        # Second claim on already-initialized guild returns False without overwriting
        claimed_again = await self.repo.claim_security_setup(
            98, 105, exempt_channel_ids=[999]
        )
        self.assertFalse(claimed_again)

        await self.repo.close()
        self.repo = await open_repository(self.settings)

        cfg = await self.repo.config(98)
        self.assertTrue(cfg.security_initialized)
        self.assertEqual(cfg.security_member_role_id, 102)
        self.assertEqual(cfg.security_exempt_channel_ids, [300, 201])

        await self.repo.configure(98, security_exempt_channel_ids=[300, 205, 205, 400])
        await self.repo.close()
        self.repo = await open_repository(self.settings)

        updated = await self.repo.config(98)
        self.assertEqual(updated.security_exempt_channel_ids, [300, 205, 400])

    async def test_birthday_config_and_user_birthday_persistence_and_due_roles(
        self,
    ) -> None:
        custom_bd = BirthdayConfig(
            enabled=True,
            channel_id=501,
            birthday_role_id=601,
            reward_mooncoin=7500,
            timezone="Asia/Ho_Chi_Minh",
            announce_hour=8,
            ping_everyone=True,
            outside_text="🎂 Happy Birthday {user}!",
            embed_title="🎉 Chúc mừng {username}!",
            embed_description="Chúc mừng tại {server} {age_text} +{reward}",
            embed_color="#FFD1DC",
            embed_banner_url="https://cdn.example.com/bday.gif",
        )
        await self.repo.configure(99, birthday=custom_bd)

        b1 = UserBirthday(
            guild_id=99,
            id=1001,
            day=29,
            month=2,
            year=2000,
            last_celebrated_year=None,
            active_birthday_role_until=1_800_000_500,
        )
        b2 = UserBirthday(
            guild_id=99,
            id=1002,
            day=15,
            month=8,
            year=None,
            last_celebrated_year=2025,
            active_birthday_role_until=1_800_090_000,
        )
        await self.repo.save_user_birthday(b1)
        await self.repo.save_user_birthday(b2)

        await self.repo.close()
        self.repo = await open_repository(self.settings)

        loaded_cfg = await self.repo.config(99)
        self.assertIsInstance(loaded_cfg.birthday, BirthdayConfig)
        self.assertEqual(loaded_cfg.birthday, custom_bd)

        coerced = GuildConfig(
            100,
            birthday={  # type: ignore[arg-type]
                "reward_mooncoin": -50,
                "announce_hour": 99,
                "unknown_future_key": "ignored",
            },
        )
        self.assertEqual(coerced.birthday.reward_mooncoin, 0)
        self.assertEqual(coerced.birthday.announce_hour, 23)

        loaded_b1 = await self.repo.user_birthday(99, 1001)
        self.assertEqual(loaded_b1, b1)
        self.assertEqual(loaded_b1.user_id, 1001)

        guild_rows = await self.repo.list_guild_birthdays(99)
        self.assertEqual({r.user_id for r in guild_rows}, {1001, 1002})

        due_early = await self.repo.due_birthday_roles(1_800_001_000)
        self.assertEqual([r.user_id for r in due_early], [1001])

        claimed = await self.repo.claim_birthday_celebration(99, 1001, 2026)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.last_celebrated_year, 2026)
        # Idempotent: claiming same calendar year again returns None
        self.assertIsNone(await self.repo.claim_birthday_celebration(99, 1001, 2026))
        # Next year succeeds
        claimed_next = await self.repo.claim_birthday_celebration(99, 1001, 2027)
        self.assertIsNotNone(claimed_next)
        self.assertEqual(claimed_next.last_celebrated_year, 2027)

        self.assertTrue(await self.repo.delete_user_birthday(99, 1002))
        self.assertFalse(await self.repo.delete_user_birthday(99, 1002))
        self.assertIsNone(await self.repo.user_birthday(99, 1002))

    async def test_server_frame_backup_persistence_across_restart(self) -> None:
        frame = ServerFrameBackup(
            guild_id=0,
            id=555000111,
            backup_id="555000111",
            source_guild_id=555000111,
            source_guild_name="Moonys Frame",
            created_at=1_800_005_000,
            server_profile={
                "name": "Moonys Frame",
                "verification_level": "medium",
                "explicit_content_filter": "all_members",
                "icon_url": "https://cdn.example.com/icon.png",
            },
            default_role_permissions=104324673,
            roles=[
                {
                    "old_id": 9001,
                    "name": "Member",
                    "permissions": 0,
                    "color": 0x42966A,
                    "hoist": False,
                    "mentionable": False,
                    "position": 1,
                }
            ],
            categories=[
                {"old_id": 8001, "name": "Thông Tin", "position": 0, "overwrites": []}
            ],
            channels=[
                {
                    "old_id": 7001,
                    "type": "text",
                    "name": "✅・xác-minh",
                    "category_old_id": 8001,
                    "category_name": "Thông Tin",
                    "position": 0,
                    "topic": "Verify",
                    "slowmode_delay": 0,
                    "nsfw": False,
                    "bitrate": None,
                    "user_limit": None,
                    "overwrites": [],
                }
            ],
            bot_configs_snapshot={
                "guild_config": {
                    "guild_id": 555000111,
                    "security_initialized": True,
                    "security_member_role_id": 9001,
                    "security_verify_channel_id": 7001,
                },
                "autoresponder_rules": [],
            },
        )
        await self.repo.save_server_frame_backup(frame)
        await self.repo.close()
        self.repo = await open_repository(self.settings)

        by_latest = await self.repo.server_frame_backup("latest")
        by_source = await self.repo.server_frame_backup(555000111)
        self.assertIsNotNone(by_latest)
        self.assertIsNotNone(by_source)
        self.assertEqual(by_latest.source_guild_id, 555000111)
        self.assertEqual(by_latest.source_guild_name, "Moonys Frame")
        self.assertEqual(by_latest.default_role_permissions, 104324673)
        self.assertEqual(by_latest.roles, frame.roles)
        self.assertEqual(by_latest.categories, frame.categories)
        self.assertEqual(by_latest.channels, frame.channels)
        self.assertEqual(by_latest.bot_configs_snapshot, frame.bot_configs_snapshot)
        self.assertEqual(by_source.source_guild_id, 555000111)
