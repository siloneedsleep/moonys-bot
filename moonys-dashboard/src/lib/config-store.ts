import { randomUUID } from "node:crypto";
import { type Document, type Long } from "mongodb";
import { groups } from "./config-fields";
import { validateLevelingBounds } from "./config-validation";
import { mongoClient, moonysDb } from "./mongodb";
import { snowflakeToLong } from "./snowflake";

export type RecordDocument = { _id: string; guild: Long; key: number | Long; bucket: string; score: number | Long; body: Document };
export const recordId = (bucket: string, guild: string, id = "0") => `${bucket}/${guild}/${id}`;

export async function existingGuild(guild: string): Promise<boolean> {
  snowflakeToLong(guild);
  const record = await (await moonysDb()).collection<RecordDocument>("records").findOne({ _id: recordId("config", guild) }, { projection: { _id: 1 } });
  return record !== null;
}

export async function readConfig(guild: string, group: string): Promise<Document> {
  if (!Object.hasOwn(groups, group)) throw new Error("Nhóm không hợp lệ");
  const row = await (await moonysDb()).collection<RecordDocument>("records").findOne({ _id: recordId(groups[group].bucket, guild) });
  return row?.body ?? {};
}

export async function updateConfig(guild: string, group: string, changes: Record<string, unknown>, actor: string): Promise<void> {
  const bucket = groups[group].bucket;
  const id = snowflakeToLong(guild);
  const client = await mongoClient();
  const db = await moonysDb();
  const records = db.collection<RecordDocument>("records");
  const session = client.startSession();
  try {
    await session.withTransaction(async () => {
      if (!await records.findOne({ _id: recordId("config", guild) }, { session, projection: { _id: 1 } })) throw new Error("Server không tồn tại");
      if (group === "leveling") {
        const current = await records.findOne({ _id: recordId(bucket, guild) }, { session, projection: { body: 1 } });
        validateLevelingBounds(current?.body ?? {}, changes);
      }
      const updates = Object.fromEntries(Object.entries(changes).map(([key, value]) => [`body.${key}`, value]));
      await records.updateOne({ _id: recordId(bucket, guild) }, {
        $set: updates,
        $setOnInsert: { guild: id, key: 0, bucket, score: 0, "body.guild_id": id, "body.id": 0 },
      }, { session, upsert: true });
      await db.collection("dashboard_audit_logs").insertOne({ actor, action: "config.update", guild_id: id, target: bucket, fields: Object.keys(changes), created_at: new Date() }, { session });
      await db.collection<{ _id: string; guild_id: Long; bucket: string; revision: string }>("dashboard_change_revisions").updateOne(
        { _id: `${bucket}/${guild}` }, { $set: { guild_id: id, bucket, revision: randomUUID() } }, { session, upsert: true },
      );
    });
  } finally { await session.endSession(); }
}
