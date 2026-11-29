import { z } from "zod";

/** A deliberately restricted regex subset; the bot also applies a match timeout. */
export function validateRegex(pattern: string): boolean {
  if (!pattern || pattern.length > 200) return false;
  let escaped = false, inClass = false, quantifiers = 0;
  for (let i = 0; i < pattern.length; i++) {
    const char = pattern[i];
    if (escaped) { if (/\d/.test(char)) return false; escaped = false; continue; }
    if (char === "\\") { escaped = true; continue; }
    if (char === "[") { inClass = true; continue; }
    if (char === "]" && inClass) { inClass = false; continue; }
    if (inClass) continue;
    if (char === "(" && pattern[i + 1] === "?") return false;
    if (char === "*" || char === "+" || char === "?" || char === "{") {
      if (pattern[i - 1] === ")" || ++quantifiers > 1) return false;
    }
  }
  if (escaped || inClass) return false;
  try { new RegExp(pattern, "iu"); return true; } catch { return false; }
}

export const ruleSchema = z.object({
  trigger: z.string().trim().min(1).max(200),
  match_mode: z.enum(["exact", "contains", "startswith", "regex"]),
  response_text: z.string().trim().min(1).max(2000),
  use_embed: z.boolean(), reply_to_message: z.boolean(), delete_trigger: z.boolean(),
  cooldown_seconds: z.number().int().min(0).max(86400), enabled: z.boolean(),
}).strict().refine(rule => rule.match_mode !== "regex" || validateRegex(rule.trigger), { message: "Regex không hợp lệ hoặc quá phức tạp.", path: ["trigger"] });

export type RuleInput = z.infer<typeof ruleSchema>;
