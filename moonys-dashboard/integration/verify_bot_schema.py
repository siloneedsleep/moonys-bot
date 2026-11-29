"""Cross-check dashboard writes with the bot's actual Mongo repository."""

import asyncio
import os

from motor.motor_asyncio import AsyncIOMotorClient

from bot.database.adapter import MongoRepository
from bot.database.models import (
    AutoResponderStore,
    BoosterConfig,
    GuildConfig,
    LevelingConfig,
    UserEconomy,
)


async def main() -> None:
    guild, user = 1516046884609720350, 914831312295165982
    client = AsyncIOMotorClient(os.environ["MONGO_TEST_URI"])
    repo = MongoRepository(client, "moonys_test")
    try:
        config = await repo.get(GuildConfig, guild)
        assert config.trap == user and not config.anti_raid_enabled
        assert config.greeter.welcome_1_title == "Chào cũ"
        wallet = await repo.get(UserEconomy, guild, user)
        assert (wallet.balance, wallet.wallet, wallet.bank) == (1200, 1200, 200)
        booster = await repo.get(BoosterConfig, guild)
        assert booster.enabled and booster.channel_id == user
        assert booster.accent_color == 0xF47FFF and booster.reward_xp == 125
        leveling = await repo.get(LevelingConfig, guild)
        assert 30 <= leveling.xp_per_message_min <= leveling.xp_per_message_max <= 50
        assert leveling.booster_xp_multiplier == 1.5
        rules = await repo.get(AutoResponderStore, guild)
        assert len(rules.rules) == 1 and not rules.rules[0].enabled
        wallet.bank += 1
        await repo.save(wallet)
    finally:
        await repo.close()


if __name__ == "__main__":
    asyncio.run(main())
