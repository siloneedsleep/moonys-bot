export function epochSeconds(value: unknown): number | null {
  if (typeof value !== "number" && typeof value !== "string") return null;
  if (typeof value === "string" && !/^\d+(?:\.\d+)?$/.test(value)) return null;
  const result = Number(value);
  return Number.isFinite(result) && result > 0 ? result : null;
}

export function updatePercent(start: unknown, end: unknown, now: number): number | null {
  const from = epochSeconds(start), to = epochSeconds(end);
  if (from === null || to === null || to <= from || !Number.isFinite(now)) return null;
  return Math.round(Math.max(0, Math.min(1, (now - from) / (to - from))) * 100);
}

export function discordMessageLink(guild: string, channel: unknown, message: unknown): string | null {
  const id = (value: unknown) => typeof value === "string" && /^[1-9]\d{16,19}$/.test(value);
  if (!id(guild) || !id(channel) || !id(message)) return null;
  return `https://discord.com/channels/${guild}/${channel}/${message}`;
}
