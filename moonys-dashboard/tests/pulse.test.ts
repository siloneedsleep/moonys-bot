import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { PulseSnapshot } from "../src/components/pulse";
import { discordMessageLink, epochSeconds, updatePercent } from "../src/lib/pulse";

const guild = "1516046884609720350", channel = "1516046884609720351", message = "1516046884609720352";

test("pulse progress and links handle bounds and malformed data", () => {
  assert.equal(updatePercent(100, 200, 50), 0);
  assert.equal(updatePercent(100, 200, 150), 50);
  assert.equal(updatePercent(100, 200, 300), 100);
  assert.equal(updatePercent(100, 100, 150), null);
  assert.equal(updatePercent("bad", 200, 150), null);
  assert.equal(epochSeconds(null), null);
  assert.equal(epochSeconds("1700000000"), 1700000000);
  assert.equal(discordMessageLink(guild, channel, message), `https://discord.com/channels/${guild}/${channel}/${message}`);
  assert.equal(discordMessageLink(guild, "javascript:alert(1)", message), null);
  assert.equal(discordMessageLink(guild, 1516046884609720351, message), null);
});

test("pulse renders real activity safely and describes empty data", () => {
  const data = {
    observedAt: 150,
    booster: { configured: true, enabled: true, channelId: channel },
    leveling: { enabled: true, chat: true, voice: false, members: 8 },
    updates: [{ id: "update/1", name: "Moonys v2", startAt: 100, endAt: 200, channelId: channel, messageId: message }],
    polls: [{ id: "poll/1", question: "<script>alert(1)</script>", participants: 3, anonymous: true, endAt: 200, channelId: channel, messageId: message }],
  };
  const html = renderToStaticMarkup(createElement(PulseSnapshot, { guild, data, loading: false, error: "", refresh: () => undefined }));
  assert.match(html, /Moonys Pulse/);
  assert.match(html, /href="\/config\?tab=booster"/);
  assert.match(html, /href="\/config\?tab=leveling"/);
  assert.match(html, /Moonys v2/);
  assert.match(html, /50%/);
  assert.match(html, /3 người tham gia/);
  assert.match(html, /Ẩn danh/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /aria-label="Tiến trình/);
  const empty = renderToStaticMarkup(createElement(PulseSnapshot, { guild, data: {}, loading: false, error: "", refresh: () => undefined }));
  assert.match(empty, /Chưa có bản cập nhật/);
  assert.match(empty, /Chưa có bình chọn/);
});
