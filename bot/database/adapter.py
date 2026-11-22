from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict
from typing import Any, TypeVar
from urllib.parse import parse_qs, urlsplit

import aiosqlite
import certifi
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorClientSession
from pymongo import DESCENDING
from pymongo.errors import ServerSelectionTimeoutError

from bot.config import Settings
from bot.database.models import (
    AutoResponderRule,
    AutoResponderStore,
    BirthdayConfig,
    BotPresenceConfig,
    GiveawayTemplateConfig,
    GreeterConfig,
    GuildConfig,
    Record,
    SecurityBlacklist,
    ServerFrameBackup,
    UserBirthday,
    VerifiedMemberToken,
)
from bot.utils.i18n import normalize_lang

R = TypeVar("R", bound=Record)
T = TypeVar("T")
Document = dict[str, Any]


class Transaction(ABC):
    @abstractmethod
    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        raise NotImplementedError

    @abstractmethod
    async def put(self, item: Record) -> None:
        raise NotImplementedError

    @abstractmethod
    async def delete(self, item: Record) -> None:
        raise NotImplementedError

    @abstractmethod
    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
        raise NotImplementedError

    @abstractmethod
    async def due(self, bucket: str, cutoff: int) -> list[Document]:
        raise NotImplementedError

    async def find(self, model: type[R], guild: int, key: int = 0) -> R | None:
        data = await self.read(model.bucket, guild, key)
        return model(**data) if data is not None else None

    async def get(self, model: type[R], guild: int, key: int = 0) -> R:
        return await self.find(model, guild, key) or model(guild, key)


class Repository(ABC):
    def __init__(self) -> None:
        self._config: dict[int, GuildConfig] = {}
        self._config_writer = asyncio.Lock()
        self._presence_writer = asyncio.Lock()
        self._autoresponder_writer = asyncio.Lock()

    async def config(self, guild: int) -> GuildConfig:
        if guild not in self._config:
            loaded = await self.get(GuildConfig, guild)
            self._config.setdefault(guild, loaded)
        return deepcopy(self._config[guild])

    @abstractmethod
    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None:
        raise NotImplementedError

    async def get(self, model: type[R], guild: int, key: int = 0) -> R:
        return await self.run(lambda tx: tx.get(model, guild, key))

    async def find(self, model: type[R], guild: int, key: int = 0) -> R | None:
        return await self.run(lambda tx: tx.find(model, guild, key))

    async def save(self, item: Record) -> None:
        await self.run(lambda tx: tx.put(item))
        if isinstance(item, GuildConfig):
            self._config[item.guild_id] = deepcopy(item)

    async def ranked(
        self, model: type[R], guild: int, limit: int | None
    ) -> list[Document]:
        return await self.run(lambda tx: tx.ranked(model.bucket, guild, limit))

    async def due(self, model: type[R], cutoff: int) -> list[Document]:
        return await self.run(lambda tx: tx.due(model.bucket, cutoff))

    async def delete(self, item: Record) -> None:
        await self.run(lambda tx: tx.delete(item))

    async def configure(self, guild: int, **changes: Any) -> GuildConfig:
        async def update(tx: Transaction) -> GuildConfig:
            config = await tx.get(GuildConfig, guild)
            for name, value in changes.items():
                if name == "language":
                    value = normalize_lang(value)
                elif name == "anti_nuke_punishment":
                    value = "ban" if str(value).strip().lower() == "ban" else "strip"
                elif name in (
                    "whitelisted_user_ids",
                    "trusted_bot_ids",
                    "event_manager_role_ids",
                    "event_manager_user_ids",
                    "security_exempt_channel_ids",
                ):
                    value = list(dict.fromkeys(int(uid) for uid in value if uid))
                elif name == "greeter" and isinstance(value, dict):
                    value = GreeterConfig(**value)
                elif name == "birthday" and isinstance(value, dict):
                    value = BirthdayConfig(**value)
                elif name == "giveaway_presets" and isinstance(value, dict):
                    value = {
                        str(k).strip().lower(): (
                            v
                            if isinstance(v, GiveawayTemplateConfig)
                            else GiveawayTemplateConfig(**v)
                        )
                        for k, v in value.items()
                        if str(k).strip()
                    }
                elif name == "active_giveaway_preset":
                    value = str(value or "default").strip().lower()
                elif name in (
                    "voice_stay_channel_id",
                    "security_member_role_id",
                    "security_verify_channel_id",
                    "security_log_channel_id",
                ):
                    value = int(value) if value else None
                setattr(config, name, value)
            await tx.put(config)
            return config

        async with self._config_writer:
            config = await self.run(update)
            self._config[guild] = config
            return deepcopy(config)

    async def claim_security_setup(
        self,
        guild: int,
        member_role_id: int,
        exempt_channel_ids: list[int] | tuple[int, ...] = (),
    ) -> bool:
        cleaned_exempt = list(
            dict.fromkeys(int(cid) for cid in exempt_channel_ids if cid)
        )

        async def claim(tx: Transaction) -> tuple[GuildConfig, bool]:
            config = await tx.get(GuildConfig, guild)
            if config.security_initialized:
                return config, False
            config.security_initialized = True
            config.security_member_role_id = member_role_id
            config.security_exempt_channel_ids = cleaned_exempt
            await tx.put(config)
            return config, True

        async with self._config_writer:
            try:
                config, claimed = await self.run(claim)
            except BaseException:
                self._config.pop(guild, None)
                raise
            self._config[guild] = config
            return claimed

    async def verified_member(self, user_id: int) -> VerifiedMemberToken | None:
        return await self.find(VerifiedMemberToken, 0, user_id)

    async def save_verified_member(self, token: VerifiedMemberToken) -> None:
        await self.save(token)

    async def replace_verified_member(
        self, token: VerifiedMemberToken, *, expected_refresh_token: str
    ) -> bool:
        async def replace(tx: Transaction) -> bool:
            current = await tx.find(VerifiedMemberToken, 0, token.user_id)
            if current is None or current.refresh_token != expected_refresh_token:
                return False
            await tx.put(token)
            return True

        return await self.run(replace)

    async def list_verified_members(
        self,
        limit: int | None = None,
        *,
        source_guild_id: int | None = None,
        destination_guild_id: int | None = None,
    ) -> list[VerifiedMemberToken]:
        if limit is not None and limit <= 0:
            return []

        async def select(tx: Transaction) -> list[VerifiedMemberToken]:
            blocked = {
                entry["user_id"]
                for entry in await tx.ranked(SecurityBlacklist.bucket, 0, None)
            }
            records = await tx.ranked(VerifiedMemberToken.bucket, 0, None)
            eligible: list[VerifiedMemberToken] = []
            for record in records:
                if record["user_id"] in blocked:
                    continue
                token = VerifiedMemberToken(**record)
                if (
                    source_guild_id is not None
                    and token.source_guild_id != source_guild_id
                ):
                    continue
                if destination_guild_id is not None and not token.allows_restore_to(
                    destination_guild_id
                ):
                    continue
                eligible.append(token)
                if len(eligible) == limit:
                    break
            return eligible

        return await self.run(select)

    async def count_verified_members(
        self,
        *,
        source_guild_id: int | None = None,
        destination_guild_id: int | None = None,
    ) -> int:
        return len(
            await self.list_verified_members(
                source_guild_id=source_guild_id,
                destination_guild_id=destination_guild_id,
            )
        )

    async def security_blacklist_entry(self, user_id: int) -> SecurityBlacklist | None:
        return await self.find(SecurityBlacklist, 0, user_id)

    async def add_security_blacklist(self, entry: SecurityBlacklist) -> None:
        await self.save(entry)

    async def remove_security_blacklist(self, user_id: int) -> bool:
        async def remove(tx: Transaction) -> bool:
            entry = await tx.find(SecurityBlacklist, 0, user_id)
            if entry is None:
                return False
            await tx.delete(entry)
            return True

        return await self.run(remove)

    async def list_security_blacklist(
        self, limit: int | None = None
    ) -> list[SecurityBlacklist]:
        records = await self.ranked(SecurityBlacklist, 0, limit)
        return [SecurityBlacklist(**record) for record in records]

    async def count_security_blacklist(self) -> int:
        return len(await self.list_security_blacklist())

    async def presence(self) -> BotPresenceConfig:
        return await self.get(BotPresenceConfig, 0, 0)

    async def save_presence(self, **changes: Any) -> BotPresenceConfig:
        async def update(tx: Transaction) -> BotPresenceConfig:
            current = await tx.get(BotPresenceConfig, 0, 0)
            for name, value in changes.items():
                setattr(current, name, value)
            await tx.put(current)
            return current

        async with self._presence_writer:
            return deepcopy(await self.run(update))

    async def autoresponder_rules(self, guild: int) -> list[AutoResponderRule]:
        store = await self.get(AutoResponderStore, guild, 0)
        return deepcopy(store.rules)

    async def save_autoresponder_rule(
        self, rule: AutoResponderRule
    ) -> list[AutoResponderRule]:
        async def upsert(tx: Transaction) -> list[AutoResponderRule]:
            store = await tx.get(AutoResponderStore, rule.guild_id, 0)
            for idx, existing in enumerate(store.rules):
                if existing.rule_id == rule.rule_id:
                    store.rules[idx] = rule
                    break
            else:
                store.rules.append(rule)
            await tx.put(store)
            return store.rules

        async with self._autoresponder_writer:
            return deepcopy(await self.run(upsert))

    async def delete_autoresponder_rule(
        self, guild: int, rule_id: str
    ) -> tuple[bool, list[AutoResponderRule]]:
        target_id = rule_id.strip().lower()

        async def remove(tx: Transaction) -> tuple[bool, list[AutoResponderRule]]:
            store = await tx.get(AutoResponderStore, guild, 0)
            before = len(store.rules)
            store.rules = [r for r in store.rules if r.rule_id != target_id]
            deleted = len(store.rules) != before
            if deleted:
                await tx.put(store)
            return deleted, store.rules

        async with self._autoresponder_writer:
            deleted, updated = await self.run(remove)
            return deleted, deepcopy(updated)

    async def user_birthday(self, guild: int, user_id: int) -> UserBirthday | None:
        return await self.find(UserBirthday, guild, user_id)

    async def save_user_birthday(self, record: UserBirthday) -> None:
        await self.save(record)

    async def delete_user_birthday(self, guild: int, user_id: int) -> bool:
        async def remove(tx: Transaction) -> bool:
            existing = await tx.find(UserBirthday, guild, user_id)
            if existing is None:
                return False
            await tx.delete(existing)
            return True

        return await self.run(remove)

    async def list_guild_birthdays(self, guild: int) -> list[UserBirthday]:
        rows = await self.ranked(UserBirthday, guild, None)
        return [UserBirthday(**row) for row in rows]

    async def due_birthday_roles(self, cutoff: int) -> list[UserBirthday]:
        rows = await self.due(UserBirthday, cutoff)
        return [UserBirthday(**row) for row in rows]

    async def claim_birthday_celebration(
        self, guild: int, user_id: int, year: int
    ) -> UserBirthday | None:
        async def claim(tx: Transaction) -> UserBirthday | None:
            record = await tx.find(UserBirthday, guild, user_id)
            if record is None or record.last_celebrated_year == year:
                return None
            record.last_celebrated_year = year
            await tx.put(record)
            return record

        return await self.run(claim)

    async def save_server_frame_backup(self, backup: ServerFrameBackup) -> None:
        async def store(tx: Transaction) -> None:
            if backup.source_guild_id > 0:
                per_guild = ServerFrameBackup(
                    guild_id=0,
                    id=backup.source_guild_id,
                    backup_id=str(backup.source_guild_id),
                    source_guild_id=backup.source_guild_id,
                    source_guild_name=backup.source_guild_name,
                    created_at=backup.created_at,
                    server_profile=deepcopy(backup.server_profile),
                    default_role_permissions=backup.default_role_permissions,
                    roles=deepcopy(backup.roles),
                    categories=deepcopy(backup.categories),
                    channels=deepcopy(backup.channels),
                    bot_configs_snapshot=deepcopy(backup.bot_configs_snapshot),
                )
                await tx.put(per_guild)
            latest = ServerFrameBackup(
                guild_id=0,
                id=0,
                backup_id="latest",
                source_guild_id=backup.source_guild_id,
                source_guild_name=backup.source_guild_name,
                created_at=backup.created_at,
                server_profile=deepcopy(backup.server_profile),
                default_role_permissions=backup.default_role_permissions,
                roles=deepcopy(backup.roles),
                categories=deepcopy(backup.categories),
                channels=deepcopy(backup.channels),
                bot_configs_snapshot=deepcopy(backup.bot_configs_snapshot),
            )
            await tx.put(latest)

        await self.run(store)

    async def server_frame_backup(
        self, backup_id: str | int = "latest"
    ) -> ServerFrameBackup | None:
        if isinstance(backup_id, int):
            key = backup_id
        else:
            cleaned = (backup_id or "latest").strip().lower()
            if cleaned in ("", "latest"):
                key = 0
            elif cleaned.isascii() and cleaned.isdecimal():
                key = int(cleaned)
            else:
                return None
        return await self.find(ServerFrameBackup, 0, key)


class SQLiteTransaction(Transaction):
    def __init__(self, connection: aiosqlite.Connection) -> None:
        self.connection = connection

    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND guild=? AND id=?",
            (bucket, guild, key),
        ) as cursor:
            row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    async def put(self, item: Record) -> None:
        await self.connection.execute(
            "INSERT INTO records VALUES (?,?,?,?,?) ON CONFLICT(bucket,guild,id) "
            "DO UPDATE SET score=excluded.score, body=excluded.body",
            (item.bucket, item.guild_id, item.id, item.rank, json.dumps(asdict(item))),
        )

    async def delete(self, item: Record) -> None:
        await self.connection.execute(
            "DELETE FROM records WHERE bucket=? AND guild=? AND id=?",
            (item.bucket, item.guild_id, item.id),
        )

    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND guild=? "
            "ORDER BY score DESC,id ASC LIMIT ?",
            (bucket, guild, -1 if limit is None else limit),
        ) as cursor:
            return [json.loads(row[0]) for row in await cursor.fetchall()]

    async def due(self, bucket: str, cutoff: int) -> list[Document]:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND score > 0 AND score <= ? "
            "ORDER BY score ASC,id ASC",
            (bucket, cutoff),
        ) as cursor:
            return [json.loads(row[0]) for row in await cursor.fetchall()]


class SQLiteRepository(Repository):
    def __init__(self, connection: aiosqlite.Connection) -> None:
        super().__init__()
        self.tx = SQLiteTransaction(connection)
        self.lock = asyncio.Lock()

    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        async with self.lock:
            connection = self.tx.connection
            try:
                await connection.execute("BEGIN IMMEDIATE")
                result = await operation(self.tx)
                await connection.commit()
                return result
            except BaseException:
                await connection.rollback()
                raise

    async def close(self) -> None:
        await self.tx.connection.close()


class MongoTransaction(Transaction):
    def __init__(self, collection: Any, session: AsyncIOMotorClientSession) -> None:
        self.collection = collection
        self.session = session

    @staticmethod
    def identity(bucket: str, guild: int, key: int) -> str:
        return f"{bucket}/{guild}/{key}"

    async def read(self, bucket: str, guild: int, key: int) -> Document | None:
        doc = await self.collection.find_one(
            {"_id": self.identity(bucket, guild, key)},
            session=self.session,
        )
        return doc["body"] if doc else None

    async def put(self, item: Record) -> None:
        identity = self.identity(item.bucket, item.guild_id, item.id)
        await self.collection.replace_one(
            {"_id": identity},
            {
                "_id": identity,
                "guild": item.guild_id,
                "bucket": item.bucket,
                "key": item.id,
                "score": item.rank,
                "body": asdict(item),
            },
            upsert=True,
            session=self.session,
        )

    async def delete(self, item: Record) -> None:
        await self.collection.delete_one(
            {"_id": self.identity(item.bucket, item.guild_id, item.id)},
            session=self.session,
        )

    async def ranked(
        self, bucket: str, guild: int, limit: int | None
    ) -> list[Document]:
        if limit == 0:
            return []
        cursor = self.collection.find(
            {"guild": guild, "bucket": bucket}, session=self.session
        )
        cursor = cursor.sort([("score", DESCENDING), ("key", 1)])
        if limit is not None:
            cursor = cursor.limit(limit)
        return [doc["body"] async for doc in cursor]

    async def due(self, bucket: str, cutoff: int) -> list[Document]:
        cursor = self.collection.find(
            {"bucket": bucket, "score": {"$gt": 0, "$lte": cutoff}},
            session=self.session,
        )
        cursor = cursor.sort([("score", 1), ("key", 1)])
        return [doc["body"] async for doc in cursor]


class MongoRepository(Repository):
    def __init__(self, client: AsyncIOMotorClient, database: str) -> None:
        super().__init__()
        self.client = client
        self.collection = client[database].records

    async def run(self, operation: Callable[[Transaction], Awaitable[T]]) -> T:
        async def execute(session: AsyncIOMotorClientSession) -> T:
            return await operation(MongoTransaction(self.collection, session))

        async with await self.client.start_session() as session:
            return await session.with_transaction(execute)

    async def close(self) -> None:
        self.client.close()


def _mongo_client_kwargs(uri: str) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"serverSelectionTimeoutMS": 15000}
    parsed = urlsplit(uri)
    params = {k.lower(): v[-1].lower() for k, v in parse_qs(parsed.query).items() if v}
    tls_explicit = params.get("tls", params.get("ssl"))
    uses_tls = (
        parsed.scheme.lower() == "mongodb+srv" and tls_explicit != "false"
    ) or tls_explicit == "true"
    # Only pass certifi's CA bundle when TLS is enabled so local plain-TCP replica sets keep working.
    if uses_tls and "tlscafile" not in params and "ssl_ca_certs" not in params:
        kwargs["tlsCAFile"] = certifi.where()
    return kwargs


async def open_repository(settings: Settings) -> Repository:
    if settings.mongo_uri:
        client: AsyncIOMotorClient = AsyncIOMotorClient(
            settings.mongo_uri, **_mongo_client_kwargs(settings.mongo_uri)
        )
        try:
            try:
                status = await client.admin.command("hello")
            except ServerSelectionTimeoutError as exc:
                detail = str(exc)
                if (
                    "TLSV1_ALERT_INTERNAL_ERROR" in detail
                    or "SSL handshake failed" in detail
                ):
                    raise RuntimeError(
                        "MongoDB TLS handshake failed. If using MongoDB Atlas, whitelist this host's IP "
                        "(or 0.0.0.0/0 for dynamic containers) under Atlas -> Network Access -> IP Access List, "
                        "or clear MONGO_URI in .env to run on SQLite."
                    ) from exc
                raise
            if not (status.get("setName") or status.get("msg") == "isdbgrid"):
                raise RuntimeError("MONGO_URI must connect to a replica set or mongos.")
            repo = MongoRepository(client, settings.database)
            await repo.collection.create_index(
                [("bucket", 1), ("guild", 1), ("score", -1), ("key", 1)],
            )
            await repo.collection.create_index(
                [("bucket", 1), ("score", 1), ("key", 1)],
            )
            return repo
        except BaseException:
            client.close()
            raise
    settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    connection = await aiosqlite.connect(settings.sqlite_path, timeout=15)
    try:
        await connection.executescript(
            "PRAGMA journal_mode=WAL;"
            "CREATE TABLE IF NOT EXISTS records (bucket TEXT, guild INTEGER, id INTEGER,"
            "score INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(bucket,guild,id));"
            "CREATE INDEX IF NOT EXISTS ranking ON records(bucket,guild,score DESC,id);"
            "CREATE INDEX IF NOT EXISTS schedule ON records(bucket,score,id);"
        )
    except BaseException:
        await connection.close()
        raise
    return SQLiteRepository(connection)
