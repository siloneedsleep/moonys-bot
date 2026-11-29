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

On Linux or macOS, use `.venv/bin/python` and `cp .env.example .env`. Run one process per bot token. Slash commands sync to `1363104385135153192`.

| Storage | Configuration |
| --- | --- |
| SQLite | Leave `MONGO_URI` empty. Set `SQLITE_PATH` to a persistent local disk. The default is `data/moonys.sqlite3`. |
| MongoDB | Set `MONGO_URI` to an Atlas cluster, replica set, or sharded deployment and set `MONGO_DATABASE`. Multi-document transactions commit wallet and household changes together. A connection failure stops startup so the bot cannot silently switch ledgers. |

## Configure the server

Open **/setup** as an administrator. Choose a dedicated honeypot, security logs, staff alerts, an interrogation parent, and the quarantine and staff roles. Auto-create places the honeypot at the top. The anti-nuke exemption has a separate role selector. The server owner or bot owner can configure channel filters, module switches, raid thresholds, minimum account age, and the staff-action threshold.

Place Moonys above the roles it manages. Grant **View Audit Log**, **Manage Server**, **Manage Channels**, **Manage Roles**, **Ban Members**, **Moderate Members**, and **Manage Messages**. Its working channels need **View Channel**, **Read Message History**, **Send Messages**, and **Embed Links**. Quarantine also uses **Create Private Threads**, **Manage Threads**, and **Send Messages in Threads**. Discord limits permission changes to privileges the bot can manage. Panic deployments that must restore arbitrary server permissions need a bot role with the corresponding privileges.

Keep security logs and staff alerts in staff-visible channels. Use a regular text channel for the interrogation parent. Moonys invites the subject and members of the configured staff roles to each private thread. Discord also gives administrators and moderators with **Manage Threads** access. [Discord thread permissions](https://docs.discord.com/developers/topics/threads#permissions)

## Bảo vệ máy chủ

Moonys chạy một bot và chỉ đồng bộ slash vào máy chủ `1363104385135153192`. Chủ server hoặc Owner BOT dùng `/antiraid` để bật tắt Anti-Raid, Anti-Nuke và Anti-Scam, chỉnh ngưỡng, chọn kênh nhật ký và quản lý danh sách tin cậy.

- `/panic [reason]` khóa chat và thoại công khai. `/unpanic` phục hồi quyền đã lưu.
- `/quarantine <member> [reason]` cách ly thành viên và lưu role. `/unquarantine <member>` phục hồi quyền xem kênh và trả role.
- Cấp quyền Xem Audit Log, Quản lý Vai trò, Quản lý Kênh, Quản lý Máy chủ và quyền điều hành tương ứng. Đặt role bot trên role cần quản lý.

## Commands

| Area | Commands |
| --- | --- |
| Moderation | `/panic`, `/unpanic`, `/quarantine member [reason]` |
| MoonCoin | `/bal`, `/daily`, `/work`, `/hunt`, `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` |
| Marriage | `/marry`, `/love`, `/couple-bank` (deposit or withdraw), `/home` (view or upgrade), `/divorce` |

Each command in the table also accepts the configured prefix (default `m!` or compact `m`). Setup is slash-only. Economy and marriage filters use the parent channel for threads. Administrators bypass channel filters. Module switches apply to everyone.

- **Panic** saves permission masks, channel overwrites, category sync state, and the verification level before editing Discord. It retains the snapshot after a partial failure. Fix the reported permission or hierarchy issue and repeat the same panic command. The unlock, logs, case, and appeal buttons survive restarts.
- **Anti-scam** scans the honeypot and forwarded snapshots. High-risk posts trigger quarantine when configured or a timeout with a DM appeal form. Plain posts in the honeypot trigger a 24-hour timeout and a DM appeal form. Staff review appeals and can lift timeouts in Discord.
- **MoonCoin** daily streaks and couple interactions reset at midnight UTC. A ring costs 500 and is consumed on acceptance. Each home tier adds 5% to both partners’ daily and work rewards. Divorce charges 20% of the bank rounded up, then splits the remainder. Any odd coin goes to the lower Discord user ID.

## Verify

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The suite uses temporary SQLite databases and simulated Discord API responses. Set `MOONYS_TEST_MONGO_URI` to a test replica set to run the ledger suite against MongoDB. Each test creates and drops its own uniquely named database.


## Thông báo cập nhật và bình chọn

- Owner BOT dùng `/update start` hoặc `mupdate start` để soạn thông báo với Gemini, xem trước rồi đăng tiến trình. `/update finish <tracker_id>` và `/update cancel <tracker_id>` kết thúc hoặc hủy sớm. Thanh tiến trình là ước tính theo thời gian; bot không tự sao lưu hay triển khai phần mềm.
- Chủ server hoặc Owner BOT dùng `/vote create`, `/vote list`, `/vote end <poll_id>` và `/vote delete <poll_id>`. Thành viên có thể bỏ hoặc rút phiếu bằng nút; danh sách phiếu ẩn danh không hiển thị cho bất kỳ ai qua bot.
- `GEMINI_UPDATE_MODEL` tùy chọn ưu tiên hơn `GEMINI_STATUS_MODEL`; mặc định dùng `gemini-3.1-pro-preview`. Cần `GEMINI_API_KEY` hợp lệ.
- Với bình chọn ẩn danh, đặt `VOTE_ANONYMOUS_SECRET` là chuỗi ngẫu nhiên dài và giữ ổn định qua các lần chạy. Nếu để trống, bot dùng `DISCORD_TOKEN` để tạo mã HMAC; đổi token trong lúc bình chọn đang mở sẽ khiến bot không thể liên kết phiếu cũ với người bỏ phiếu.
- Các lệnh `/fun quest`, `/fun checklist`, `/fun my`, `/fun pray` và `/fun curse` nằm trong nhóm `/fun` để dành chỗ trong giới hạn slash; các prefix cũ vẫn hoạt động.


## Booster và cấp độ thành viên

- Chủ server hoặc Owner BOT dùng `/booster setup` để chọn kênh, bật thông báo, chỉnh giao diện và quà boost. Nút gửi thử không cộng thưởng. `/boosters` hiển thị danh sách người đang boost và tiến độ của server.
- `/rank [member]`, `/rankcard <màu #RRGGBB>` và `/levels [page]` cho phép xem và tùy chỉnh thẻ hạng. Lệnh prefix tương ứng vẫn hoạt động, gồm `mrank`, `mlvl`, `mrankcard` và `mlevels`.
- Cấp thành viên trong `/rank` dùng XP chat/voice riêng. Cấp kinh tế hiện trong ví và tính hạn mức chuyển MoonCoin vẫn giữ nguyên theo dữ liệu hiện có.
- Chủ server hoặc Owner BOT dùng `/levelconfig` để thiết lập XP chat/voice, hệ số booster và vai trò thưởng; `/leveladmin add|set|reset <member> [amount]` quản lý XP. Role thưởng phải nằm dưới bot và không có quyền quản trị.
- Bật Server Members Intent trong Discord Developer Portal. Khử sự kiện boost trùng dựa trên bộ nhớ của tiến trình trong 10 giây; phần quà và XP được ghi trong một giao dịch SQLite hoặc MongoDB.

## Moonys Pulse trên dashboard

Dashboard có bảng Pulse theo dõi cập nhật đang chạy, tổng người tham gia bình chọn, trạng thái booster và cấp độ. Cấu hình booster/cấp độ chỉ owner dashboard được thay đổi; dùng `/levelconfig` trong Discord để quản lý vai trò thưởng. Xem [hướng dẫn dashboard](moonys-dashboard/README.md) để biết cách chạy và kiểm thử.
