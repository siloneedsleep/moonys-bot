import { NextRequest, NextResponse } from "next/server";
import { existingGuild, recordId, type RecordDocument } from "../../../../lib/config-store";
import { isResponse, requireSession } from "../../../../lib/http";
import { moonysDb } from "../../../../lib/mongodb";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    const guildId = snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const records = (await moonysDb()).collection<RecordDocument>("records");
    const [booster, leveling, members, updates, polls] = await Promise.all([
      records.findOne({ _id: recordId("booster_config", guild) }, { projection: { "body.enabled": 1, "body.channel_id": 1 } }),
      records.findOne({ _id: recordId("leveling_config", guild) }, { projection: { "body.enabled": 1, "body.chat_enabled": 1, "body.voice_enabled": 1, "body.booster_xp_multiplier": 1 } }),
      records.countDocuments({ guild: guildId, bucket: "user_level_data" }),
      records.find({ guild: guildId, bucket: "update_progress", "body.status": "running" }, {
        projection: { "body.release_name": 1, "body.started_at": 1, "body.end_at": 1, "body.channel_id": 1, "body.message_id": 1 },
      }).sort({ "body.started_at": -1, _id: -1 }).limit(5).toArray(),
      records.aggregate([
        { $match: { guild: guildId, bucket: "vote_poll", "body.closed": false } },
        { $sort: { "body.created_at": -1, _id: -1 } },
        { $limit: 5 },
        { $project: {
          _id: 1, question: "$body.question", anonymous: "$body.anonymous", endAt: "$body.end_at",
          channelId: "$body.channel_id", messageId: "$body.message_id",
          participants: { $size: { $objectToArray: { $cond: [{ $eq: [{ $type: "$body.votes" }, "object"] }, "$body.votes", {}] } } },
        } },
      ]).toArray(),
    ]);
    const b = booster?.body ?? {};
    const level = leveling?.body ?? {};
    return NextResponse.json(jsonSafe({
      observedAt: Math.floor(Date.now() / 1000),
      booster: { configured: booster !== null, enabled: b.enabled === true, channelId: b.channel_id ?? null },
      leveling: { enabled: level.enabled !== false, chat: level.chat_enabled !== false, voice: level.voice_enabled !== false,
        boosterMultiplier: level.booster_xp_multiplier ?? 1.5, members },
      updates: updates.map(row => ({ id: row._id, name: row.body.release_name, startAt: row.body.started_at,
        endAt: row.body.end_at, channelId: row.body.channel_id, messageId: row.body.message_id })),
      polls: polls.map(row => ({ id: row._id, question: row.question, anonymous: row.anonymous === true,
        endAt: row.endAt ?? null, participants: row.participants, channelId: row.channelId, messageId: row.messageId })),
    }), { headers: { "Cache-Control": "no-store" } });
  } catch {
    return NextResponse.json({ error: "Không thể tải nhịp hoạt động. Hãy thử lại." }, { status: 503 });
  }
}
