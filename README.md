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

On Linux or macOS, use `.venv/bin/python` and `cp .env.example .env`. Run one process per bot token. Slash commands sync to `DEV_GUILD_ID`, which defaults to `1516046884609720350`.

| Storage | Configuration |
| --- | --- |
| SQLite | Leave `MONGO_URI` empty. Set `SQLITE_PATH` to a persistent local disk. The default is `data/moonys.sqlite3`. |
| MongoDB | Set `MONGO_URI` to an Atlas cluster, replica set, or sharded deployment and set `MONGO_DATABASE`. Multi-document transactions commit wallet and household changes together. A connection failure stops startup so the bot cannot silently switch ledgers. |

## Configure the server

Open **/setup** as an administrator. Choose a dedicated honeypot, security logs, staff alerts, an interrogation parent, and the quarantine and staff roles. Auto-create places the honeypot at the top. The anti-nuke exemption has a separate role selector. Configure channel filters, module switches, raid velocity, account age, and the staff-action threshold from the same panel.

Place Moonys above the roles it manages. Grant **View Audit Log**, **Manage Server**, **Manage Channels**, **Manage Roles**, **Ban Members**, **Moderate Members**, and **Manage Messages**. Its working channels need **View Channel**, **Read Message History**, **Send Messages**, and **Embed Links**. Quarantine also uses **Create Private Threads**, **Manage Threads**, and **Send Messages in Threads**. Discord limits permission changes to privileges the bot can manage. Panic deployments that must restore arbitrary server permissions need a bot role with the corresponding privileges.

Keep security logs and staff alerts in staff-visible channels. Use a regular text channel for the interrogation parent. Moonys invites the subject and members of the configured staff roles to each private thread. Discord also gives administrators and moderators with **Manage Threads** access. [Discord thread permissions](https://docs.discord.com/developers/topics/threads#permissions)

## Moonys Security

1. Bật **Server Members Intent** cho ứng dụng **Moonys Security** và đăng ký `https://moonys.siloneedsleep.xyz/callback` trong **OAuth2 → Redirects**. Đặt `SECURITY_BOT_TOKEN`, `SECURITY_CLIENT_ID` và `SECURITY_CLIENT_SECRET` của ứng dụng này trong `.env` trên máy chạy bot. Hai ứng dụng dùng chung `python -m bot.main` và cùng cơ sở dữ liệu.
2. Cài Moonys Security vào server với `bot` và `applications.commands`. Đặt role của bot trên role Member. Cấp quyền quản lý kênh và role, tạo lời mời, ghim tin nhắn và các quyền kênh cần thiết để tạo panel và đặt quyền cho kênh xác minh.
3. Trỏ HTTPS công khai tới web server của bot. Với Cloudflare Tunnel chạy cùng máy, đặt route tới `http://127.0.0.1:8080` hoặc cổng `SECURITY_WEB_PORT` đang dùng. Với cổng public do hosting cấp, đặt `SECURITY_WEB_PORT` bằng cổng đó, đặt `SECURITY_TLS_CERT` và `SECURITY_TLS_KEY` tới chứng chỉ và khóa của origin, rồi cấu hình Cloudflare Origin Rule trùng hostname và cổng với TLS Full (strict). Giữ token, client secret và khóa TLS ngoài Git.
4. Kiểm tra `https://moonys.siloneedsleep.xyz/health` trả HTTP 200 và `/callback` hiện trang hướng dẫn khi chưa có mã OAuth. Chủ server hoặc Owner BOT mới chạy `/start`. Xác nhận sẽ khóa các kênh cộng đồng và thu role Member hiện có, vì vậy hãy kiểm tra callback HTTPS trước khi xác nhận.

`/security-stats` hiển thị trạng thái, `/security-blacklist` quản lý danh sách chặn, và `/pull [limit]` phục hồi thành viên đã đồng ý. Nếu chuyển server, đặt `SECURITY_RESTORE_GUILD_ID` cho server đích và cài Moonys Security ở đó trước khi xin phép thành viên. Bot chỉ phục hồi tới server mà thành viên đã đồng ý. Discord cho phép thành viên thu hồi quyền trong **Authorized Apps**. Đổi `SECURITY_CLIENT_SECRET` sẽ yêu cầu thành viên xác minh lại vì bot dùng secret này để mã hóa token đã lưu. [Discord Developer Policy](https://support-dev.discord.com/hc/en-us/articles/8563934450327-Discord-Developer-Policy)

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
