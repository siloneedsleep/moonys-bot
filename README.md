# Moonys BOT

Moonys combines Discord moderation, a MoonCoin economy, and shared households. Each server has its own settings, balances, cases, and panic snapshots.

## Run

Use Python 3.11 or later. Run these commands from the repository root on Windows.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set `DISCORD_TOKEN` in `.env`. Enable **Server Members Intent** and **Message Content Intent** in the Discord Developer Portal. Install the app in your server with the `bot` and `applications.commands` scopes. [Discord gateway intents](https://docs.discord.com/developers/events/gateway#privileged-intents)

```powershell
.\.venv\Scripts\python.exe -m bot.main
```

On Linux or macOS, use `.venv/bin/python` and `cp .env.example .env`. Run one bot process per token. Optional `DEV_GUILD_ID` scopes slash-command sync to a test server. Leave it empty for global registration.

| Storage | Configuration |
| --- | --- |
| SQLite | Leave `MONGO_URI` empty. Set `SQLITE_PATH` to a persistent local disk. The default is `data/moonys.sqlite3`. |
| MongoDB | Set `MONGO_URI` to an Atlas cluster, replica set, or sharded deployment and set `MONGO_DATABASE`. Multi-document transactions commit wallet and household changes together. A connection failure stops startup so the bot cannot silently switch ledgers. |

## Configure the server

Open **/setup** as an administrator. Choose a dedicated honeypot, security logs, staff alerts, an interrogation parent, and the quarantine and staff roles. Auto-create places the honeypot at the top. The anti-nuke exemption has a separate role selector. Configure channel filters, module switches, raid velocity, account age, and the staff-action threshold from the same panel.

Place Moonys above the roles it manages. Grant **View Audit Log**, **Manage Server**, **Manage Channels**, **Manage Roles**, **Ban Members**, **Moderate Members**, and **Manage Messages**. Its working channels need **View Channel**, **Read Message History**, **Send Messages**, and **Embed Links**. Quarantine also uses **Create Private Threads**, **Manage Threads**, and **Send Messages in Threads**. Discord limits permission changes to privileges the bot can manage. Panic deployments that must restore arbitrary server permissions need a bot role with the corresponding privileges.

Keep security logs and staff alerts in staff-visible channels. Use a regular text channel for the interrogation parent. Moonys invites the subject and members of the configured staff roles to each private thread. Discord also gives administrators and moderators with **Manage Threads** access. [Discord thread permissions](https://docs.discord.com/developers/topics/threads#permissions)

## Commands

| Area | Commands |
| --- | --- |
| Moderation | `/panic on`, `/panic off`, `/quarantine member [reason]` |
| MoonCoin | `/bal`, `/daily`, `/work`, `/hunt`, `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` |
| Marriage | `/marry`, `/love`, `/couple-bank` (deposit or withdraw), `/home` (view or upgrade), `/divorce` |

Each command in the table also accepts the configured prefix (default `m!` or compact `m`). Setup is slash-only. Economy and marriage filters use the parent channel for threads. Administrators bypass channel filters. Module switches apply to everyone.

- **Panic** saves permission masks, channel overwrites, category sync state, and the verification level before editing Discord. It retains the snapshot after a partial failure. Fix the reported permission or hierarchy issue and repeat the same panic command. The unlock, logs, case, and appeal buttons survive restarts.
- **Anti-scam** scans the honeypot and forwarded snapshots. High-risk posts trigger a ban and 24 hours of message cleanup. Plain posts trigger a 24-hour timeout and a DM appeal form. Staff review appeals and can lift timeouts in Discord.
- **MoonCoin** daily streaks and couple interactions reset at midnight UTC. A ring costs 500 and is consumed on acceptance. Each home tier adds 5% to both partners’ daily and work rewards. Divorce charges 20% of the bank rounded up, then splits the remainder. Any odd coin goes to the lower Discord user ID.

## Verify

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The suite uses temporary SQLite databases and simulated Discord API responses. Set `MOONYS_TEST_MONGO_URI` to a test replica set to run the ledger suite against MongoDB. Each test creates and drops its own uniquely named database.
