import { NextRequest, NextResponse } from "next/server";
import { existingGuild, recordId, type RecordDocument } from "../../../../lib/config-store";
import { isResponse, requireSession } from "../../../../lib/http";
import { moonysDb, pingDatabase } from "../../../../lib/mongodb";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    const guildId = snowflakeToLong(guild);
    if (!await existingGuild(guild)) return NextResponse.json({ error: "Server không tồn tại." }, { status: 404 });
    const db = await moonysDb();
    const records = db.collection<RecordDocument>("records");
    const query = (bucket: string) => ({ guild: guildId, bucket });
    const [health, wallets, balance, couples, tickets, openTickets, ticketStats, pending, approved, voice, panels, auto, config, panic, logs] = await Promise.all([
      pingDatabase(), records.countDocuments(query("wallet")),
      records.aggregate([{ $match: query("wallet") }, { $group: { _id: null, wallet: { $sum: "$body.balance" }, bank: { $sum: "$body.bank" } } }]).next(),
      records.countDocuments(query("couple")), records.countDocuments(query("ticket_record")),
      records.countDocuments({ ...query("ticket_record"), "body.status": "open" }),
      records.aggregate([{ $match: { ...query("ticket_record"), "body.rating": { $gte: 1, $lte: 5 } } }, { $group: { _id: null, average: { $avg: "$body.rating" } } }]).next(),
      records.countDocuments({ ...query("confession_entry"), "body.status": "pending" }), records.countDocuments({ ...query("confession_entry"), "body.status": "approved" }),
      records.countDocuments(query("temp_voice_room")), records.countDocuments(query("pick_role_panel")),
      records.findOne({ _id: recordId("autoresponder", guild) }), records.findOne({ _id: recordId("config", guild) }),
      records.findOne({ _id: recordId("panic", guild) }),
      db.collection("dashboard_audit_logs").find({ guild_id: guildId }).sort({ created_at: -1 }).limit(10).toArray(),
    ]);
    const configBody = config?.body || {};
    return NextResponse.json(jsonSafe({ health, wallets, walletTotal: balance?.wallet ?? 0, bankTotal: balance?.bank ?? 0, couples, tickets, openTickets,
      ticketAverage: ticketStats?.average ?? null, pendingConfessions: pending, approvedConfessions: approved, voiceRooms: voice,
      pickPanels: panels, autoRules: Array.isArray(auto?.body?.rules) ? auto.body.rules.length : 0,
      security: { raid: configBody.anti_raid_enabled ?? true, nuke: configBody.anti_nuke_enabled ?? true, scam: configBody.anti_scam_enabled ?? true,
        verify: configBody.verify_initialized ?? false, panic: panic !== null }, logs }));
  } catch { return NextResponse.json({ error: "Không thể tải tổng quan." }, { status: 503 }); }
}
