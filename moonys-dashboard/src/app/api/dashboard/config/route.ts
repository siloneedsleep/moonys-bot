import { NextRequest, NextResponse } from "next/server";
import { configRequest, InvalidLevelingConfig, parseConfigChanges } from "../../../../lib/config-validation";
import { existingGuild, readConfig, updateConfig } from "../../../../lib/config-store";
import { groups, getPath } from "../../../../lib/config-fields";
import { checkOrigin, failure, isResponse, limitedJson, requireSession } from "../../../../lib/http";
import { jsonSafe, snowflakeToLong } from "../../../../lib/snowflake";

export async function GET(request: NextRequest) {
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    const guild = request.nextUrl.searchParams.get("guild") || "";
    const group = request.nextUrl.searchParams.get("group") || "";
    snowflakeToLong(guild);
    if (!Object.hasOwn(groups, group) || !await existingGuild(guild)) return NextResponse.json({ error: "Không tìm thấy cấu hình." }, { status: 404 });
    const data = await readConfig(guild, group);
    const values = Object.fromEntries(groups[group].fields.map(field => [field.path, jsonSafe(getPath(data, field.path) ?? field.default)]));
    return NextResponse.json({ values });
  } catch { return NextResponse.json({ error: "Không thể tải cấu hình." }, { status: 503 }); }
}

export async function PATCH(request: NextRequest) {
  if (!checkOrigin(request)) return NextResponse.json({ error: "Yêu cầu không hợp lệ." }, { status: 403 });
  let body: ReturnType<typeof configRequest.parse>;
  let changes: Record<string, unknown>;
  try {
    const user = await requireSession();
    if (isResponse(user)) return user;
    try {
      body = configRequest.parse(await limitedJson(request));
      changes = parseConfigChanges(body.group, body.values);
    } catch (error) { return failure(error); }
    if (user.role !== "owner" && (["security", "booster", "leveling"].includes(body.group) || Object.hasOwn(changes, "greeter.auto_role_ids") || Object.hasOwn(changes, "banned_user_ids"))) {
      return NextResponse.json({ error: "Chỉ owner được thay đổi các mục này." }, { status: 403 });
    }
    await updateConfig(body.guildId, body.group, changes, user.username);
    return NextResponse.json({ ok: true });
  } catch (error) {
    if (error instanceof InvalidLevelingConfig) return failure(error);
    return NextResponse.json({ error: "Không thể lưu cấu hình. Hãy kiểm tra kết nối và thử lại." }, { status: 503 });
  }
}
