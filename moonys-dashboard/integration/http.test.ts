import assert from "node:assert/strict";
import { execFile, spawn, type ChildProcess } from "node:child_process";
import { mkdir } from "node:fs/promises";
import { createServer } from "node:net";
import { resolve } from "node:path";
import { test } from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";
import { Long, MongoClient } from "mongodb";
import { MongoMemoryReplSet } from "mongodb-memory-server";

async function unusedPort(): Promise<number> {
  return new Promise((resolvePort, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (!address || typeof address === "string") return reject(new Error("Không tìm được cổng kiểm thử"));
      server.close(error => error ? reject(error) : resolvePort(address.port));
    });
  });
}

test("production HTTP flow with MongoDB transactions and access controls", { timeout: 300000 }, async () => {
  const cache = resolve(".test-cache", "mongodb");
  await mkdir(cache, { recursive: true });
  process.env.MONGOMS_DOWNLOAD_DIR = cache;
  const repl = await MongoMemoryReplSet.create({ instanceOpts: [{ launchTimeout: 45000 }], replSet: { count: 1 } });
  let server: ChildProcess | undefined;
  let client: MongoClient | undefined;
  let logs = "";
  try {
    const uri = repl.getUri();
    client = await new MongoClient(uri, { promoteLongs: false }).connect();
    const db = client.db("moonys_test");
    const guild = "1516046884609720350", member = "914831312295165982";
    const guildId = Long.fromString(guild), memberId = Long.fromString(member);
    const records = db.collection<{ _id: string; guild: Long; key: Long | number; bucket: string; score: number; body: Record<string, unknown> }>("records");
    await records.insertMany([
      { _id: `config/${guild}/0`, guild: guildId, key: 0, bucket: "config", score: 0, body: { guild_id: guildId, id: 0, anti_raid_enabled: true, greeter: { welcome_1_title: "Chào cũ" }, giveaway_presets: { test: { title_active: "Sự kiện" } } } },
      { _id: `wallet/${guild}/${member}`, guild: guildId, key: memberId, bucket: "wallet", score: 1000, body: { guild_id: guildId, id: memberId, balance: 1000, wallet: 1000, bank: 200, daily_streak: 3 } },
      { _id: `confession_entry/${guild}/4660`, guild: guildId, key: 4660, bucket: "confession_entry", score: 0, body: { guild_id: guildId, id: 4660, author_id: memberId, author_hash: "#ABCD", status: "pending", content: "Nội dung thử nghiệm", publishing: false } },
      { _id: `pick_role_panel/${guild}/123`, guild: guildId, key: 123, bucket: "pick_role_panel", score: 0, body: { guild_id: guildId, id: 123, title: "Vai trò" } },
      { _id: `update_progress/${guild}/123`, guild: guildId, key: 123, bucket: "update_progress", score: 1, body: { guild_id: guildId, id: 123, status: "running", release_name: "Moonys v2", started_at: 1700000000, end_at: 1800000000, channel_id: memberId, message_id: memberId, body_markdown: "internal-release-secret" } },
      { _id: `vote_poll/${guild}/456`, guild: guildId, key: 456, bucket: "vote_poll", score: 1, body: { guild_id: guildId, id: 456, closed: false, anonymous: true, question: "Cộng đồng muốn hoạt động gì?", created_at: 1700000000, end_at: null, channel_id: memberId, message_id: memberId, votes: { "private-voter-key": [0], "another-private-key": [1] } } },
      { _id: `vote_poll/1516046884609720351/457`, guild: Long.fromString("1516046884609720351"), key: 457, bucket: "vote_poll", score: 1, body: { guild_id: Long.fromString("1516046884609720351"), id: 457, closed: false, question: "Dữ liệu server khác", votes: { "secret": [0] } } },
    ]);
    const port = await unusedPort();
    const base = `http://127.0.0.1:${port}`;
    server = spawn(process.execPath, [resolve("node_modules", "next", "dist", "bin", "next"), "start", "--hostname", "127.0.0.1", "--port", String(port)], {
      env: { ...process.env, MONGO_URI: uri, MONGO_DB_NAME: "moonys_test", DASHBOARD_SESSION_SECRET: "test-secret-012345678901234567890123456789", DASHBOARD_INITIAL_ADMIN_PASSWORD: "initial-password-long", DASHBOARD_PUBLIC_ORIGIN: "https://siloneedsleep.xyz" },
      stdio: ["ignore", "pipe", "pipe"], windowsHide: true,
    });
    server.stdout?.on("data", chunk => { logs += String(chunk); });
    server.stderr?.on("data", chunk => { logs += String(chunk); });
    let ready = false;
    for (let i = 0; i < 120; i++) {
      try { if ((await fetch(`${base}/moonys/api/health`)).ok) { ready = true; break; } } catch { /* Server is starting. */ }
      if (server.exitCode !== null) break;
      await delay(250);
    }
    assert.ok(ready, `Dashboard did not start: ${logs}`);
    const call = (path: string, options: RequestInit = {}, cookie = "", origin = base) => fetch(`${base}/moonys${path}`, {
      ...options, redirect: "manual", headers: { origin, ...(cookie ? { cookie } : {}), ...(options.body ? { "content-type": "application/json" } : {}), ...options.headers },
    });
    const json = (method: string, data: unknown): RequestInit => ({ method, body: JSON.stringify(data) });
    assert.equal((await call("/api/dashboard/guilds")).status, 401);
    assert.equal((await call(`/api/dashboard/pulse?guild=${guild}`)).status, 401);
    assert.equal((await call("/security")).status, 307);
    assert.equal((await call("/api/auth/login", json("POST", { username: "Admin", password: "initial-password-long" }), "", "https://evil.example")).status, 403);
    const login = await call("/api/auth/login", json("POST", { username: "Admin", password: "initial-password-long" }), "", "https://siloneedsleep.xyz");
    assert.equal(login.status, 200, logs);
    const header = login.headers.get("set-cookie") || "";
    assert.match(header, /HttpOnly/i);
    assert.match(header, /Path=\/moonys/i);
    assert.match(header, /SameSite=lax/i);
    const owner = header.split(";")[0];
    assert.deepEqual((await (await call("/api/dashboard/guilds", {}, owner)).json()).guilds, [guild]);
    const pulseResponse = await call(`/api/dashboard/pulse?guild=${guild}`, {}, owner);
    assert.equal(pulseResponse.status, 200);
    const pulseText = await pulseResponse.text();
    const pulse = JSON.parse(pulseText);
    assert.equal(pulse.updates[0].name, "Moonys v2");
    assert.equal(pulse.polls[0].participants, 2);
    assert.equal(pulse.polls[0].anonymous, true);
    assert.doesNotMatch(pulseText, /private-voter-key|another-private-key|internal-release-secret|Dữ liệu server khác/);
    assert.equal((await call("/api/dashboard/pulse?guild=1516046884609720351", {}, owner)).status, 404);

    const boosterBody = { guildId: guild, group: "booster", values: { enabled: true, channel_id: member, accent_color: "#F47FFF", reward_xp: 125 } };
    assert.equal((await call("/api/dashboard/config", json("PATCH", boosterBody), owner)).status, 200);
    const boosterRow = await records.findOne({ _id: `booster_config/${guild}/0` });
    assert.equal(boosterRow?.body.accent_color, 0xf47fff);
    assert.equal(String(boosterRow?.body.channel_id), member);
    assert.ok(await db.collection("dashboard_change_revisions").findOne({ _id: `booster_config/${guild}` }));
    assert.equal((await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "leveling", values: { xp_per_message_min: 30, xp_per_message_max: 50, booster_xp_multiplier: 1.5 } }), owner)).status, 200);
    const invalidRange = await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "leveling", values: { xp_per_message_max: 29 } }), owner);
    assert.equal(invalidRange.status, 400);
    assert.equal((await records.findOne({ _id: `leveling_config/${guild}/0` }))?.body.xp_per_message_max, 50);
    const concurrent = await Promise.all([
      call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "leveling", values: { xp_per_message_min: 48 } }), owner),
      call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "leveling", values: { xp_per_message_max: 31 } }), owner),
    ]);
    assert.deepEqual(concurrent.map(response => response.status).sort(), [200, 400]);
    const levelRow = await records.findOne({ _id: `leveling_config/${guild}/0` });
    assert.ok(Number(levelRow?.body.xp_per_message_min) <= Number(levelRow?.body.xp_per_message_max));

    assert.equal((await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "security", values: { trap: member } }), owner, "https://evil.example")).status, 403);
    const config = await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "security", values: { trap: member, anti_raid_enabled: false } }), owner);
    assert.equal(config.status, 200, await config.text());
    const configRow = await records.findOne({ _id: `config/${guild}/0` });
    assert.equal(String(configRow?.body.trap), member);
    assert.equal((configRow?.body.greeter as Record<string, unknown>).welcome_1_title, "Chào cũ");
    assert.ok(await db.collection("dashboard_change_revisions").findOne({ _id: `config/${guild}` }));

    const balanceRequest = json("PATCH", { guild, userId: member, field: "wallet", action: "add", amount: 100, reason: "Kiểm thử" });
    const changes = await Promise.all([call("/api/dashboard/economy", balanceRequest, owner), call("/api/dashboard/economy", balanceRequest, owner)]);
    assert.deepEqual(changes.map(response => response.status), [200, 200]);
    const wallet = await records.findOne({ _id: `wallet/${guild}/${member}` });
    assert.equal(wallet?.body.balance, 1200);
    assert.equal(wallet?.body.wallet, 1200);
    assert.equal(wallet?.body.bank, 200);
    assert.equal(wallet?.score, 1200);
    const walletList = await (await call(`/api/dashboard/economy?guild=${guild}&search=${member}`, {}, owner)).json();
    assert.equal(walletList.rows[0].id, member);

    const rule = { trigger: "hello", match_mode: "contains", response_text: "Xin chào", use_embed: false, reply_to_message: true, delete_trigger: false, cooldown_seconds: 5, enabled: true };
    assert.equal((await call("/api/dashboard/automation", json("POST", { guild, action: "create", rule }), owner)).status, 200);
    const rules = await (await call(`/api/dashboard/automation?guild=${guild}`, {}, owner)).json();
    assert.equal((await call("/api/dashboard/automation", json("POST", { guild, action: "toggle", ruleId: rules.rules[0].rule_id, enabled: false }), owner)).status, 200);
    assert.equal((await (await call(`/api/dashboard/automation?guild=${guild}`, {}, owner)).json()).rules[0].enabled, false);

    const entries = await (await call(`/api/dashboard/community?guild=${guild}&category=confessions`, {}, owner)).json();
    assert.equal(entries.rows[0].author_id, undefined);
    assert.equal((await call("/api/dashboard/confession-action", json("POST", { guild, confessionId: "0000001234", action: "reject", reason: "Test" }), owner)).status, 202);
    assert.equal((await call("/api/dashboard/confession-action", json("POST", { guild, confessionId: "0000001234", action: "reject", reason: "Test" }), owner)).status, 409);
    assert.equal((await db.collection("dashboard_jobs").findOne({ _id: `confession/${guild}/0000001234` }))?.status, "queued");
    const backup = await (await call(`/api/dashboard/export?guild=${guild}`, {}, owner)).json();
    assert.equal(backup.configs.autoresponder.rules.length, 1);
    assert.equal(backup.pick_role_panels.length, 1);
    const python = process.platform === "win32" ? resolve("..", ".venv", "Scripts", "python.exe") : resolve("..", ".venv", "bin", "python");
    await promisify(execFile)(python, [resolve("integration", "verify_bot_schema.py")], {
      cwd: resolve(".."), env: { ...process.env, MONGO_TEST_URI: uri, PYTHONPATH: resolve("..") },
    });
    assert.equal((await records.findOne({ _id: `wallet/${guild}/${member}` }))?.body.bank, 201);

    assert.equal((await call("/api/dashboard/accounts", json("POST", { action: "create", username: "staff", password: "staff-password-long" }), owner)).status, 200);
    const staffLogin = await call("/api/auth/login", json("POST", { username: "staff", password: "staff-password-long" }));
    assert.equal(staffLogin.status, 200);
    const staff = (staffLogin.headers.get("set-cookie") || "").split(";")[0];
    assert.equal((await call("/api/dashboard/accounts", {}, staff)).status, 403);
    assert.equal((await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "security", values: { anti_raid_enabled: true } }), staff)).status, 403);
    assert.equal((await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "booster", values: { enabled: false } }), staff)).status, 403);
    assert.equal((await call("/api/dashboard/config", json("PATCH", { guildId: guild, group: "leveling", values: { voice_enabled: false } }), staff)).status, 403);
    assert.ok(await db.collection("dashboard_audit_logs").countDocuments({}) >= 7);
    assert.equal((await call("/api/auth/logout", { method: "POST" }, owner)).status, 200);
    assert.equal((await call("/api/auth/me", {}, owner)).status, 401);
  } finally {
    if (server && server.exitCode === null) {
      server.kill();
      await Promise.race([new Promise<void>(resolveExit => server?.once("exit", () => resolveExit())), delay(5000)]);
    }
    await client?.close();
    await repl.stop();
  }
});
