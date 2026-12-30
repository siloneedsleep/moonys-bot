<div align="center">

# Moonys Bot

**All-in-One Discord Community, Security, Economy & Voice AI Bot**

[![English](https://img.shields.io/badge/Lang-English-B8A9FF?style=for-the-badge)](README.md)
[![Tiếng Việt](https://img.shields.io/badge/Ngôn_ngữ-Tiếng_Việt-1F2330?style=for-the-badge)](README.vi.md)

<br />

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.6%2B-5865F2?style=flat-square&logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![MongoDB](https://img.shields.io/badge/MongoDB-Motor-47A248?style=flat-square&logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![SQLite](https://img.shields.io/badge/SQLite-aiosqlite-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Gemini AI](https://img.shields.io/badge/Google-Gemini_AI-8E75B2?style=flat-square&logo=googlegemini&logoColor=white)](https://ai.google.dev/)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg?style=flat-square)](LICENSE)

*Server protection, MoonCoin economy, shared households, leveling, seasonal events, and multimodal Voice AI — engineered for reliability with atomic SQLite/MongoDB ledgers.*

[Features](#-core-modules) • [Architecture](#-architecture) • [Quick Start](#-quick-start) • [Configuration](#%EF%B8%8F-environment-variables) • [Commands](#-command-reference) • [Testing](#-testing) • [License](#-license)

</div>

---

## ✨ Overview

**Moonys Bot** is a modular, production-grade Discord bot built with `discord.py` (50+ cogs) powering the **Moonys** ecosystem. Every guild maintains isolated settings, economic ledgers, moderation cases, and panic recovery snapshots, with seamless synchronization to the [Moonys Web Hub](https://www.siloneedsleep.xyz/moonys).

## 🧩 Core Modules

| Category | Highlights |
| :--- | :--- |
| **Security & Anti-Nuke** | Anti-Raid, Anti-Nuke, Anti-Scam honeypot scanner, `/panic` & `/unpanic` full permission snapshots, `/quarantine` with private staff interrogation threads & persistent DM appeal buttons. |
| **MoonCoin Economy** | Atomic wallet ledger (`/bal`, `/daily`, `/work`, `/hunt`, `/shop`, `/buy`, `/rob`, `/leaderboard`), Gacha, Gambling, Loans, Quests, and SePay automated donation rewards (`mdonate`). |
| **Marriage & Households** | `/marry`, `/love`, shared `/couple-bank`, upgradeable `/home` (+5% daily/work bonus per tier for both partners), and atomic `/divorce` splits. |
| **Leveling & Boosters** | Independent chat/voice XP system, customizable Pillow `/rank` & `/rankcard` (`#RRGGBB`), `/levels`, `/levelconfig`, automated reward roles, and `/booster setup` announcements with deduplicated boost rewards. |
| **Voice & Gemini AI** | Multimodal **Moonys Voice AI** (`discord-ext-voice-recv` + `edge-tts` + Gemini Audio with rotating API key pool), `/ask` text assistant, `/update` AI-drafted release tracker, Temp Voice rooms, and 24/7 Voice Stay. |
| **Community & Events** | Anonymous Confessions, Giveaways, Tickets, Birthdays, Anonymous HMAC-verified Polls (`/vote`), Auto-Responder, Reaction/Pick Roles, plus rich seasonal **Tết** & **Winter** event modules. |
| **Web Hub Sync** | Real-time state sync with Moonys Dashboard (Pulse telemetry, Mini-App arcade, Playground / Silo Zone subscriptions, audit logs). |

## 🏗️ Architecture

```mermaid
flowchart LR
    Discord["Discord Gateway & Voice (DAVE E2EE)"] <--> Core["Moonys Bot Core (discord.py 2.6+)"]
    Core --> Cogs["50+ Modular Cogs"]
    Cogs --> DB[("MongoDB (Motor) / SQLite (aiosqlite)")]
    Cogs --> AI["Google Gemini AI + Key Pool"]
    Cogs --> Audio["Edge TTS / yt-dlp / FFmpeg"]
    DB <--> Web["Moonys Web Hub & Dashboard"]
```

## 🚀 Quick Start

### Prerequisites
- **Python 3.11+** (3.11 or 3.12 recommended)
- A Discord Bot Token with **Server Members Intent** and **Message Content Intent** enabled in the [Discord Developer Portal](https://discord.com/developers/applications)
- Invite scopes: `bot` and `applications.commands`

### Installation

#### Linux / macOS
```bash
git clone https://github.com/siloneedsleep/moonys-bot.git
cd moonys-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

#### Windows (PowerShell)
```powershell
git clone https://github.com/siloneedsleep/moonys-bot.git
cd moonys-bot
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

### Run the Bot
Edit `.env` with your `DISCORD_TOKEN` (and optional `MONGO_URI` / `GEMINI_API_KEY`), then start the process:

```bash
# Linux / macOS
.venv/bin/python -m bot.main

# Windows
.\.venv\Scripts\python.exe -m bot.main
```

> **Note:** Run one process per bot token.

### Dual Storage Backends

| Backend | Configuration & Behavior |
| :--- | :--- |
| **SQLite** *(Default)* | Leave `MONGO_URI` empty and set `SQLITE_PATH` to a persistent disk path (default: `data/moonys.sqlite3`). |
| **MongoDB** *(Production)* | Set `MONGO_URI` (Atlas cluster, replica set, or sharded deployment) and `MONGO_DATABASE`. Multi-document transactions commit wallet and household changes atomically. Startup halts on connection failure so the bot never silently switches ledgers. |

## ⚙️ Environment Variables

| Variable | Required | Description |
| :--- | :---: | :--- |
| `DISCORD_TOKEN` | Yes | Discord bot token from the Developer Portal. |
| `COMMAND_PREFIX` | No | Classic prefix (default: `m!`, compact `m` also supported). |
| `MONGO_URI` | No | MongoDB connection string. Leave empty to use SQLite. |
| `MONGO_DATABASE` | No | MongoDB database name (default: `moonys`). |
| `SQLITE_PATH` | No | Local SQLite database path (default: `data/moonys.sqlite3`). |
| `DEV_GUILD_ID` | No | Optional guild ID for instant slash command synchronization. |
| `OWNER_ID` | No | Discord user ID for Tier 1 Bot Owner privileges. |
| `GEMINI_API_KEY` | No | Google Gemini API key for `/ask`, `/update`, and Voice AI. |
| `GEMINI_KEYS_FILE` | No | Path to rotating Gemini API key pool file (see `gemini_keys.example.txt`). |
| `GEMINI_MODEL` / `VOICE_AI_MODEL` | No | Override default text, update-tracker, or multimodal voice AI models. |
| `VOTE_ANONYMOUS_SECRET` | No | Stable random secret for anonymous poll HMAC hashes (falls back to `DISCORD_TOKEN`). |
| `SEPAY_*` / `DONATE_*` | No | Bank code, account info, reward role, and minimum VND threshold for SePay donations. |

See [`.env.example`](.env.example) for the complete list.

## 🛡️ Server Setup & Required Permissions

1. Run **`/setup`** as a server administrator to configure the honeypot channel, security logs, staff alerts, interrogation parent channel, quarantine role, and staff roles.
2. Place **Moonys Bot's role above** all roles it manages.
3. Grant the following permissions:
   - **Core Security:** `View Audit Log`, `Manage Server`, `Manage Channels`, `Manage Roles`, `Ban Members`, `Moderate Members`, `Manage Messages`
   - **Messaging & Quarantine:** `View Channel`, `Read Message History`, `Send Messages`, `Embed Links`, `Create Private Threads`, `Manage Threads`, `Send Messages in Threads`
4. Keep security logs and staff alerts in staff-only channels. Use a standard text channel as the interrogation parent.

## 📜 Command Reference

| Area | Slash / Prefix Commands |
| :--- | :--- |
| **Security** | `/setup`, `/antiraid`, `/panic [reason]`, `/unpanic`, `/quarantine <member> [reason]`, `/unquarantine <member>` |
| **MoonCoin** | `/bal`, `/daily`, `/work`, `/hunt`, `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` |
| **Marriage** | `/marry`, `/love`, `/couple-bank`, `/home`, `/divorce` |
| **Levels & Boosters** | `/rank [member]`, `/rankcard <#RRGGBB>`, `/levels [page]`, `/levelconfig`, `/leveladmin`, `/booster setup`, `/boosters` |
| **Polls & Updates** | `/vote create\|list\|end\|delete`, `/update start\|finish\|cancel` |
| **Fun & Social** | `/fun quest\|checklist\|my\|pray\|curse`, `/confess`, `/giveaway`, `/ticket`, `/ask` |

> Most commands accept both Slash (`/`) and Prefix (`m!` / `m`). `/setup` is slash-only.

## 📁 Project Structure

```text
moonys-bot/
├── bot/
│   ├── main.py          # Bot entrypoint, lifecycle & cog loader
│   ├── config.py        # Environment configuration & validation
│   ├── cogs/            # 50+ modular feature cogs (security, economy, AI, events...)
│   ├── database/        # Dual SQLite / MongoDB transactional repositories
│   ├── economy/         # Atomic MoonCoin ledger & reward engines
│   ├── services/        # Gemini AI, TTS, SePay & external integrations
│   ├── ui/              # Persistent Discord Views, Modals & Pillow rank cards
│   ├── locales/         # Localization strings
│   └── utils/           # Shared helpers & permission guards
├── tests/               # Automated unittest suite (SQLite & MongoDB)
├── .env.example         # Environment variable template
├── requirements.txt     # Python dependencies
├── LICENSE              # GNU General Public License v3.0
├── README.md            # English documentation
└── README.vi.md         # Vietnamese documentation
```

## 🧪 Testing

Run the full test suite using temporary SQLite databases and simulated Discord API responses:

```bash
python -m unittest discover -s tests -v
```

To also run the transactional ledger suite against a MongoDB replica set, set `MOONYS_TEST_MONGO_URI` (each test creates and drops its own isolated database).

## 📄 License

This project is licensed under the **GNU General Public License v3.0 (GPL-3.0)** — see the [LICENSE](LICENSE) file for the complete license text.

---

<div align="center">
  Built with care by <a href="https://github.com/siloneedsleep">siloneedsleep</a> • <a href="https://www.siloneedsleep.xyz/moonys">Moonys Hub</a>
</div>
