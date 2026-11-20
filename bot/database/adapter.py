from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict
from typing import Any, TypeVar

import aiosqlite
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorClientSession
from pymongo import DESCENDING

from bot.config import Settings
from bot.database.models import GuildConfig, Record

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
    async def ranked(self, bucket: str, guild: int, limit: int) -> list[Document]:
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

    async def ranked(self, model: type[R], guild: int, limit: int) -> list[Document]:
        return await self.run(lambda tx: tx.ranked(model.bucket, guild, limit))

    async def due(self, model: type[R], cutoff: int) -> list[Document]:
        return await self.run(lambda tx: tx.due(model.bucket, cutoff))

    async def delete(self, item: Record) -> None:
        await self.run(lambda tx: tx.delete(item))

    async def configure(self, guild: int, **changes: Any) -> GuildConfig:
        async def update(tx: Transaction) -> GuildConfig:
            config = await tx.get(GuildConfig, guild)
            for name, value in changes.items():
                setattr(config, name, value)
            await tx.put(config)
            return config

        async with self._config_writer:
            config = await self.run(update)
            self._config[guild] = config
            return deepcopy(config)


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

    async def ranked(self, bucket: str, guild: int, limit: int) -> list[Document]:
        async with self.connection.execute(
            "SELECT body FROM records WHERE bucket=? AND guild=? "
            "ORDER BY score DESC,id ASC LIMIT ?",
            (bucket, guild, limit),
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

    async def ranked(self, bucket: str, guild: int, limit: int) -> list[Document]:
        cursor = self.collection.find(
            {"guild": guild, "bucket": bucket}, session=self.session
        )
        cursor = cursor.sort([("score", DESCENDING), ("key", 1)]).limit(limit)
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


async def open_repository(settings: Settings) -> Repository:
    if settings.mongo_uri:
        client: AsyncIOMotorClient = AsyncIOMotorClient(
            settings.mongo_uri, serverSelectionTimeoutMS=8000
        )
        try:
            status = await client.admin.command("hello")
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
