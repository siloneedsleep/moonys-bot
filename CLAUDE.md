# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```powershell
# Run tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
# Compile check
.\.venv\Scripts\python.exe -m compileall -q bot tests
# Lint
.\.venv\Scripts\python.exe -m ruff check .
# Type check
.\.venv\Scripts\python.exe -m mypy bot
# Run bot
.\.venv\Scripts\python.exe -m bot.main
# Single test
.\.venv\Scripts\python.exe -m unittest tests.test_verify_start -v
```

## Architecture

Moonys is a Discord bot (Python 3.11+, discord.py 2.6+ with Components V2) with three sub-bots (MoonysBot, MoonysSecurityBot) sharing per-guild data. SQLite (aiosqlite) or MongoDB (Motor) backend via a unified Repository.

### Key modules
- `bot/main.py` — startup, cog discovery, global slash sync, persistent views
- `bot/database/models.py` & `adapter.py` — dataclasses + Repository (SQLite/MongoDB parity)
- `bot/services/ledger.py` — multi-account transactions (wallet/bank/household)
- `bot/ui/v2_factory.py` — Components V2 framework (V2Palette, BaseV2LayoutView, budget guards)
- `bot/ui/economy_v2.py`, `marriage_v2.py` — V2 cards for economy/marriage
- `bot/utils/checks.py` — hybrid decorators (slash+prefix), guild owner/admin checks, `MoonCog` base
- `bot/utils/command_tree.py` — global sync, clears guild-scoped commands
- `bot/utils/emoji_helper.py` — shortcode `:name:` → custom emoji at render time
- `bot/cogs/economy.py` — economy commands + `parse_bet_amount`
- `bot/cogs/admin.py` — bot admin management (owner/admin gated)
- `bot/cogs/help.py` — help command registration
- `bot/locales/vi.json` & `en.json` — must stay 100% key-parity

### Conventions
- Hybrid commands support `m!` prefix and compact `m` shorthand (e.g. `m!bal` / `mbal`)
- All economy/marriage commands tagged `category="ECONOMY"` / `"MARRIAGE"` for channel middleware
- Components V2 only — never use classic embeds for new UI
- Vietnamese default language; i18n via `guild_lang()` + `t()`
- Per-user `asyncio.Lock` for wallet mutations; ordered `min(u1,u2)->max(u1,u2)` for two-user actions
- Never allow negative balances (clamp with `max(0, val)`)
- Env: `DISCORD_TOKEN`, `COMMAND_PREFIX` (default `m!`), `ALLOWED_GUILD_ID`, `MONGO_URI` (optional), `SQLITE_PATH`