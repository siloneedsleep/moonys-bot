# Làm việc trên Moonys BOT

Moonys là bot Discord có ba phần dùng chung dữ liệu theo từng server. BotGuard bảo vệ server, MoonCoin quản lý ví cá nhân, còn hệ thống hôn nhân liên kết hai ví với một hộ gia đình. Ví dụ, khi một người nâng cấp nhà, tiền được trừ từ ngân hàng chung và cả hai người đều được cộng thưởng ở lần `/daily` hoặc `/work` tiếp theo.

Repo đích là [siloneedsleep/moonys-bot](https://github.com/siloneedsleep/moonys-bot). Hướng dẫn này dành cho người hoặc agent tiếp tục phát triển Moonys. [README.md](README.md) hướng dẫn cài bot và cấp quyền trên Discord.

## Cách phối hợp với chủ dự án

- **Khi nhận một brief, hãy triển khai trọn luồng.** Chủ dự án yêu cầu mã nguồn đầy đủ, có thể chạy được. Ví dụ, thêm một vật phẩm vào shop bao gồm hiển thị giá, kiểm tra số dư, ghi giao dịch, áp dụng hiệu ứng và trả kết quả cho người chơi. Một nút bấm chưa có xử lý vẫn là việc đang dở.
- **Giữ đúng các quyết định đã chốt trong brief.** Moonys dùng Python async, Cog theo tính năng, Components V2 cho toàn bộ hệ thống giao diện, EmbedFactory/V2Factory cho phản hồi và hai backend lưu trữ (SQLite/MongoDB). Tên lệnh, quyền được bấm nút và thời điểm trừ tiền đều là một phần hành vi người dùng nhìn thấy.
- **Viết code để lần sau còn sửa được.** Dùng type hint, theo PEP 8, đặt tên nói rõ ý nghĩa. Tái sử dụng factory, decorator, Cog cơ sở và service hiện có. Chỉ viết chú thích khi cần giải thích một quyết định khó suy ra từ code, chẳng hạn vì sao phải lưu snapshot trước khi gọi Discord.
- **Khi bàn giao, nói cụ thể bằng tiếng Việt.** Nêu phần đã làm, file cần mở và kết quả đã kiểm tra. Phân biệt test bằng Discord mô phỏng với thao tác đã thử trên server thật. Nếu công việc liên quan GitHub, ghi rõ trạng thái commit local, push hay triển khai. Đây là cách bàn giao cho Moonys dựa trên brief và trao đổi của dự án.

## Từ lệnh Discord đến dữ liệu

| Khi cần sửa | Mở file | Trách nhiệm |
| --- | --- | --- |
| Khởi động, nạp Cog, đồng bộ lệnh, tắt bot | [main.py](bot/main.py), [config.py](bot/config.py), [command_tree.py](bot/utils/command_tree.py) | Khởi tạo repository và ledger, tìm module trong `bot.cogs`, đăng ký nút quản trị bền vững, gắn middleware, dọn lệnh guild-scoped cũ và sync lệnh slash toàn cầu (Global Sync). |
| Cấu hình hoặc dữ liệu lưu theo server | [models.py](bot/database/models.py), [adapter.py](bot/database/adapter.py) | Repository cung cấp cùng một giao diện cho SQLite và MongoDB, gồm cấu hình máy chủ, sổ giao dịch, snapshot và hồ sơ điều hành. |
| Hệ thống giao diện Discord Components V2 | [v2_factory.py](bot/ui/v2_factory.py), [views.py](bot/ui/views.py) | Cung cấp Card V2, Container, Row, V2Palette, BaseV2LayoutView, tone mapping, kiểm soát giới hạn (budget guards: 40 item / 3.800 ký tự). |
| Giao diện Economy & Marriage V2 | [economy_v2.py](bot/ui/economy_v2.py), [marriage_v2.py](bot/ui/marriage_v2.py) | Toàn bộ thẻ giao diện V2 cho `/bal`, `/shop`, `/daily`, `/work`, `/hunt`, `/rob`, `/coinflip`, `/leaderboard`, `/marry`, `/home`, `/love`, `/couple-bank`. |
| Panel quản trị và cấu hình tương tác | [setup.py](bot/cogs/setup.py), [setup_v2.py](bot/ui/setup_v2.py), [security_panel_v2.py](bot/ui/security_panel_v2.py) | Setup dùng `LayoutView` và `Container`. Nút giao dịch kiểm tra quyền bấm. Nút xử lý sự cố mang ID server và vụ việc để phục hồi sau restart. |
| Phân giải Emoji server & shortcodes | [emoji_helper.py](bot/utils/emoji_helper.py) | Tự động chuyển đổi `:emoji_name:` thành custom emoji server `<:name:id>` / `<a:name:id>` bằng regex không backtracking, bảo toàn codeblock, URL, mention. |
| Bảo vệ máy chủ & Whitelist Guild | [guild_guard.py](bot/utils/guild_guard.py), [security.py](bot/cogs/security.py) | Khóa single-tenant theo `ALLOWED_GUILD_ID`. Xử lý safe-leave cho MoonysBot (bảo vệ tick xanh) và trừng phạt cho MoonysSecurityBot, chống friendly-fire. |
| Raid, anti-nuke, panic | [security.py](bot/cogs/security.py), [security_helpers.py](bot/utils/security_helpers.py), [lockdown.py](bot/services/lockdown.py) | Theo dõi lượt vào, đối chiếu audit log, kiểm tra thứ bậc role và lưu hoặc khôi phục quyền. |
| Bẫy scam và phòng cách ly | [antiscam.py](bot/cogs/antiscam.py), [quarantine.py](bot/cogs/quarantine.py) | Phân loại tin nhắn, nhận kháng nghị, lưu role gốc, quản lý private thread và quyết định của staff. |
| Cổng xác minh thành viên (Verification Gate) | [verify_start.py](bot/cogs/verify_start.py), [verify_start_v2.py](bot/ui/verify_start_v2.py) | Cấu hình `/start`, `/security-whitelist`, nút xác minh bền vững (DynamicItem), modal captcha, tự khóa kênh mới, phân loại kênh bảo vệ an toàn. |
| Tiền và hôn nhân (Backend Service) | [economy.py](bot/cogs/economy.py), [marriage.py](bot/cogs/marriage.py), [ledger.py](bot/services/ledger.py) | Cog nhận lệnh và dựng tương tác. Ledger sở hữu giá, phần thưởng, cooldown và giao dịch nhiều tài khoản. |

Ví dụ, khi sửa `/couple-bank withdraw`, bắt đầu ở `marriage.py` để xem tham số, rồi theo lệnh đến `Ledger.household`. Kiểm tra tư cách thành viên, số dư ngân hàng và cập nhật ví trong cùng giao dịch. Nếu hai người rút cùng lúc, tổng tiền đã rút phải nằm trong số dư ban đầu. Callback giao dịch MongoDB có thể chạy lại, vì vậy hãy gửi phản hồi Discord sau khi giao dịch hoàn tất.

## Lệnh và hành vi cần giữ

Bảng dưới liệt kê các nhóm lệnh chính. `/setup` là lệnh slash. Lệnh hybrid hỗ trợ prefix mặc định `m!` và prefix gọn `m`, ví dụ `m!antiraid` hoặc `mantiraid`.

| Nhóm | Lệnh | Chi tiết vận hành |
| --- | --- | --- |
| Thiết lập | `/setup` | Chỉ admin mở panel riêng tư. Chọn hoặc tạo honeypot, chọn kênh log, cảnh báo, phòng cách ly, role cách ly, role staff và role miễn anti-nuke. Cấu hình bộ lọc tối đa 25 kênh, bật tắt module và chỉnh ngưỡng phát hiện. |
| Bảo vệ | `/antiraid`, `/panic [reason]`, `/unpanic` | Chủ server hoặc Owner BOT quản lý chế độ bảo vệ và khóa khẩn cấp. |
| Cách ly | `/quarantine <member> [reason]`, `/unquarantine <member>` | Staff cách ly và phục hồi vai trò trong giới hạn thứ bậc Discord. |
| Kiếm tiền | `/bal`, `/daily`, `/work`, `/hunt` | Chuyển sang Components V2 card. Daily tính streak theo ngày UTC. Work có bậc nghề và cooldown 30 phút. Hunt có vật phẩm rơi và cooldown 15 phút. |
| Tiêu và chơi | `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` | Giao diện V2 hiện đại. Shop phân trang có chọn vật phẩm. Rob có thanh rủi ro/cooldown. Coinflip dùng nút trực quan. Bảng xếp hạng V2 có huy hiệu Top 1-3 (Gold, Silver, Bronze podium). |
| Đời sống cặp đôi | `/marry`, `/love`, `/couple-bank`, `/home`, `/divorce` | Toàn bộ luồng kết hôn, cầu hôn, ngân hàng chung, nâng cấp nhà và ly hôn được đóng gói trong các thẻ Components V2 Card và LayoutView riêng biệt. |
| Tự động hóa | `/say`, `/rules`, `/embed`, AutoResponder, Greeter, Giveaway, Birthday | Hỗ trợ phân giải tức thì emoji shortcodes dạng `:tên_emoji:` sang emoji server thật khi hiển thị. |

Mọi lệnh kinh tế và hôn nhân mang nhãn `ECONOMY` hoặc `MARRIAGE` ở cả hai cách gọi. Thread kế thừa bộ lọc của kênh cha. Admin được bỏ qua bộ lọc kênh, còn công tắc tắt module áp dụng với mọi người. Khi chặn slash command, bot trả Embed riêng tư chỉ kênh được phép nếu có. Với prefix, bot xóa tin gọi lệnh và tự xóa cảnh báo sau 5 giây.

## Vận hành bảo mật & Đồng bộ lệnh

- **Đồng bộ lệnh Slash (Global Sync):** Hệ thống sử dụng cơ chế đồng bộ lệnh toàn cầu (`await bot.tree.sync()`) để Discord hiển thị đầy đủ mục **"Commands / Lệnh"** trên hồ sơ (profile) của bot. Trong `bot/utils/command_tree.py`, bot sẽ tự động xóa các lệnh guild-scoped cũ còn sót lại trên guild phát triển (`ALLOWED_GUILD_ID` / `DEV_GUILD_ID`) trước khi kích hoạt global sync, đảm bảo không bị trùng lặp lệnh slash.
- **Bảo vệ máy chủ đơn chủ thể (Guild Whitelist Enforcement):** Bot được cấp phép độc quyền cho server chính thức `ALLOWED_GUILD_ID` (mặc định `1516046884609720350`).
  - **MoonysBot (Chế độ An toàn - Safe Mode):** Khi bị mời vào server lạ, bot thu thập telemetry (tên server, ID, owner, số lượng bot/member, người mời từ audit log), gửi cảnh báo về `SYSTEM_LOG_CHANNEL_ID`, gửi tin nhắn thông báo lịch sự đến Owner server lạ hoặc kênh hệ thống, rồi tự động rời server (`guild.leave()`) một cách an toàn. Tuyệt đối không xóa kênh hay kick/ban thành viên để bảo vệ huy hiệu Verified Bot và tuân thủ ToS Discord.
  - **MoonysSecurityBot (Chế độ Trừng phạt - Security Cleanup Mode):** Áp dụng quy trình dọn dẹp, xử lý và trừng phạt các hành vi xâm phạm trái phép.
  - **Miễn trừ tương hỗ (Mutual Bot Immunity):** Hàm `is_trusted_system_actor` đảm bảo MoonysBot, MoonysSecurityBot, Owner BOT (`ADMIN_CONTACT_ID`: `914831312295165982`) và Guild Owner luôn được miễn trừ khỏi mọi cơ chế trừng phạt/anti-nuke, chống friendly-fire.
- **Raid Mode.** Cửa sổ lượt vào kích hoạt khi chạm ngưỡng. Bot gửi cảnh báo rồi áp dụng snapshot panic trong 5 phút. Chỉ tài khoản dưới tuổi tối thiểu mới bị đuổi vì tham gia đợt raid. Hết hạn, bot thử khôi phục một lần. Snapshot ghi thời hạn để xử lý sau khi khởi động lại.
- **Anti-Nuke.** Audit Log xác định thủ phạm và đối tượng. ID audit loại sự kiện lặp giữa Gateway và các watcher. Khi tác nhân đạt ngưỡng 10 giây, bot gỡ role nguy hiểm có thể quản lý hoặc ban theo cấu hình. Người mời bot lạ phải được xác minh qua Audit Log trước khi bot xử lý. Ban/kick do bot chính thực hiện không khởi động Raid Mode.
- **Panic.** Lưu quyền chat/voice bị ảnh hưởng trước khi khóa các kênh công khai. Bỏ qua kênh Onboarding trả mã `350003`. `/unpanic` hoàn nguyên các cờ đã lưu. Các snapshot cũ có thể chứa quyền `@everyone` cấp máy chủ và vẫn khôi phục được. Nếu Discord từ chối một bước, snapshot được giữ để thử lại.
- **Cách ly.** `QuarantineSnapshot` dùng cùng bucket với hồ sơ `Case` cũ. Bot lưu các role có thể gỡ và quyền xem kênh trước khi thay đổi. `/unquarantine` trả role đã lưu và phục hồi đúng cờ quyền xem. Các vụ thẩm vấn private thread từ honeypot vẫn có thể xử lý qua bảng cũ hoặc lệnh gỡ cách ly.
- **Anti-Scam.** Tin nhắn thường và nội dung chuyển tiếp được kiểm tra phishing. Lời mời được đối chiếu qua metadata Discord. Filter xóa tin vi phạm của người ngoài Staff/danh sách tin cậy, sau đó timeout hoặc cách ly và ghi log. URL ngoài Discord được kiểm tra bằng nội dung tin nhắn, bot không tải các URL đó.

## Chạy và kiểm chứng

Dùng Python 3.11+ và cài [requirements.txt](requirements.txt). Repo đặt mức tối thiểu discord.py 2.6.4 để dùng Components V2. Sao chép [.env.example](.env.example) thành `.env` cho lần thiết lập đầu. Giữ token và URI có mật khẩu ngoài Git.

| Biến | Tác dụng |
| --- | --- |
| `DISCORD_TOKEN` | Token để đăng nhập bot chính. Bật Server Members Intent và Message Content Intent trong Developer Portal. |
| `COMMAND_PREFIX` | Đổi prefix chính. Prefix gọn `m` vẫn hoạt động. |
| `ALLOWED_GUILD_ID` | Guild ID chính thức được ủy quyền (mặc định `1516046884609720350`). |
| `ADMIN_CONTACT_ID` | Discord ID của quản trị viên tối cao/Owner BOT (mặc định `914831312295165982`). |
| `MONGO_URI`, `MONGO_DATABASE` | Chọn backend Motor. Giao dịch nhiều bản ghi cần replica set hoặc cụm sharded. Nếu URI đã đặt mà kết nối lỗi, bot dừng khởi động để bảo toàn sổ giao dịch. |
| `SQLITE_PATH` | Khi bỏ trống `MONGO_URI`, bot dùng aiosqlite. Đường dẫn mặc định là `data/moonys.sqlite3`. |

Từ gốc repo trên Windows, chạy test trước khi kết nối Discord:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy bot
.\.venv\Scripts\python.exe -m bot.main
```

## Nhật ký các mốc nâng cấp & Bàn giao gần nhất

### Mốc commit `5f75eb0` (Đã đồng bộ lên GitHub `siloneedsleep/moonys-bot`)

1. **Hệ thống giao diện Discord Components V2 ("Embed V3"):**
   - Xây dựng framework cốt lõi `bot/ui/v2_factory.py`: `V2Palette` (bảng màu tone chuẩn), `BaseV2LayoutView` (quản lý quyền sở hữu view, khóa timeout an toàn), bộ guard kiểm soát ngân sách giao diện (tối đa 40 items, 3.800 ký tự để không vi phạm Discord payload limit).
   - Tách riêng và hiện đại hóa giao diện Economy (`bot/ui/economy_v2.py`): các thẻ V2 cho `/bal`, `/shop`, `/buy`, `/daily`, `/work`, `/hunt`, `/rob`, `/coinflip`, và bảng xếp hạng `/leaderboard` kèm huy hiệu podium vinh danh Top 1-3.
   - Hiện đại hóa giao diện Marriage (`bot/ui/marriage_v2.py`): toàn bộ view V2 cho `/marry`, `/home`, `/love`, `/couple-bank`, `/divorce`.
   - Chuẩn hóa đồng bộ giao diện V2 cho các phân hệ: AutoResponder, Greeter, EmbedBuilder, Birthday, Giveaway, Security Panel, Quarantine, Admin.

2. **Cơ chế tự động phân giải Shortcode Emoji server (`bot/utils/emoji_helper.py`):**
   - Viết helper phân giải regex không backtracking, tự động tìm và chuyển các shortcode `:emoji_name:` thành custom emoji server Discord (`<:name:id>` hoặc `<a:name:id>`).
   - Giữ nguyên các định dạng có sẵn: custom emoji Discord hiện hữu, URL web, Discord timestamps (`<t:...>`), markdown code blocks và mentions.
   - Tích hợp tự động vào thời điểm hiển thị tin nhắn (render-time) của AutoResponder, Greeter, Admin (`/say`, `/rules`), `/embed`, Birthday announcements và Giveaway setup (`/gconfig`).

3. **Chuyển đổi đồng bộ Slash Command sang Global (Hiển thị tab Commands trên Profile):**
   - Tinh chỉnh `bot/utils/command_tree.py` (`sync_global_commands`) và `bot/main.py`.
   - Xóa sạch các lệnh slash guild-scoped còn sót trên guild phát triển (`ALLOWED_GUILD_ID` / `DEV_GUILD_ID`) rồi tiến hành `tree.sync()` toàn cầu.
   - Khắc phục triệt để hiện tượng trùng lặp lệnh slash và giúp hồ sơ Discord của bot tự động bật danh mục "Lệnh / Commands".

4. **Bảo vệ máy chủ đơn chủ thể & Phân quyền an toàn (`bot/utils/guild_guard.py`):**
   - Áp dụng whitelist `ALLOWED_GUILD_ID` kèm lock đồng thời chống race condition (`_ACTIVE_LOCKS`).
   - Tách biệt rõ ràng hành vi Safe Mode cho `MoonysBot` (rời an toàn, báo cáo telemetry, tránh vi phạm chính sách bot verified) và Security Cleanup cho `MoonysSecurityBot`.
   - Cơ chế miễn trừ chống xung đột/friendly-fire (`is_trusted_system_actor`) bảo vệ MoonysBot, MoonysSecurityBot, Owner BOT và Guild Owner.

5. **Kết quả kiểm thử & Chất lượng mã nguồn:**
   - **Unit Tests:** **77/77 tests vượt qua 100%** (chạy trong ~29.5s qua Python `unittest`).
   - **Static Analysis:** `ruff check .` và `mypy bot` 0 lỗi trên toàn bộ source files.
   - **Git Status:** Đã commit và push sạch sẽ lên nhánh `main` của repository GitHub `siloneedsleep/moonys-bot` với commit hash `5f75eb0`.

### Mốc nâng cấp mới nhất: Cổng Xác Minh Tự Động (Verification Gate System - Part 1 & Part 2)

1. **Mở rộng lược đồ cơ sở dữ liệu (`GuildConfig` & `Repository`):**
   - Bổ sung 7 trường cấu hình bảo mật vào `bot/database/models.py` và `bot/database/adapter.py` với khả năng tương thích 2 chiều (SQLite/MongoDB):
     - `verify_initialized: bool = False`
     - `verify_member_role_id: Optional[int] = None`
     - `verify_channel_id: Optional[int] = None`
     - `verify_message_id: Optional[int] = None`
     - `verify_exempt_channel_ids: list[int] = field(default_factory=list)`
     - `verify_mode: str = "button"` (`"button"` hoặc `"captcha"`)
     - `verify_lock_new_channels: bool = True`

2. **Cơ chế cốt lõi & Runtime cổng xác minh (`bot/cogs/verify_start.py`):**
   - **Hàm kiểm định an toàn thuần túy:**
     - `validate_verify_member_role`: Chặn `@everyone`, role hệ thống (`managed`, `tags is not None`), role cao hơn hoặc ngang quyền bot (`role >= guild.me.top_role`), role có quyền nguy hiểm (`administrator`, `manage_guild`, `manage_roles`, `manage_channels`, `ban_members`, `kick_members`, `mention_everyone`).
     - `classify_channel_lock_action`: Phân loại kênh chính xác thành `"SKIP_PRIVATE"` (bảo toàn kênh nội bộ staff), `"SKIP_EXEMPT"` (kênh/danh mục whitelist miễn trừ), `"SKIP_GATEWAY"` (kênh cổng xác minh), hoặc `"LOCK_FOR_VERIFY"`.
     - `is_strip_exempt_member`: Miễn trừ gỡ role đối với bot, Server Owner, Owner BOT và thành viên có role quản trị nguy hiểm.
   - **Nút tương tác bền vững & Captcha:**
     - `VerifyGateButton` (`discord.ui.DynamicItem` với pattern `r"^verify:gate:(?P<guild_id>\d+)$"`): Đăng ký toàn cục tại `setup_hook` của bot, hoạt động vĩnh viễn qua mọi lần bot restart mà không phụ thuộc message cache.
     - `CaptchaVerifyModal`: Hiển thị mã bảo mật ngẫu nhiên (6 ký tự) yêu cầu người dùng gõ lại chính xác trước khi cấp role.
     - Cơ chế chống spam đa luồng (`get_verify_user_lock` + `asyncio.Lock` per user/guild).
     - Chặn tương tác nếu người dùng đang bị cách ly (`QuarantineSnapshot`).
   - **Tương tác Greeter & Event Listeners:**
     - `Greeter.on_member_join`: Tự động lọc bỏ `verify_member_role_id` khỏi danh sách auto-role khi `verify_initialized = True` để buộc thành viên mới phải xác minh qua cổng.
     - `on_guild_channel_create`: Tự động thiết lập quyền ẩn `@everyone` và hiện cho role xác minh trên các kênh công khai mới tạo (nếu `verify_lock_new_channels = True`).
     - `on_raw_message_delete`: Tự động đặt lại `verify_message_id = None` khi tin nhắn cổng xác minh bị xóa.

3. **Giao diện Components V2 & Các lệnh quản trị (`bot/ui/verify_start_v2.py`):**
   - **Lệnh `/start` (`@is_guild_owner()`):**
     - Bảng điều khiển thiết lập Components V2 khóa người gọi (`author_id` check).
     - Cho phép chọn role thành viên chính thức (`RoleSelect`), chọn danh mục/kênh miễn trừ (`ChannelSelect`), nút chuyển đổi chế độ (`1 chạm / Captcha`), nút bật tắt gỡ role cũ (`strip_old_roles`), nút bật tắt tự động khóa kênh mới (`lock_new_channels`).
     - Quy trình kích hoạt chuẩn: tái sử dụng kênh có sẵn chứa tên `xác-minh`/`verify` trước khi tạo mới kênh `#✅・xác-minh`, gửi và ghim thẻ xác minh trước, sau đó khóa các kênh công khai an toàn (bắt lỗi `350003` của Discord Onboarding và giãn cách `asyncio.sleep(0.25)` tránh rate-limit). Chỉ lưu `verify_initialized = True` sau khi thẻ cổng đã gửi thành công.
   - **Lệnh `/security-whitelist` (`@is_guild_owner()`):**
     - Quản lý danh sách kênh miễn trừ, gửi lại thẻ xác minh (`_handle_whitelist_repost`), đồng bộ quyền cho toàn bộ kênh (`_handle_whitelist_sync`), hoặc đặt lại hoàn toàn hệ thống cổng xác minh với xác nhận 2 bước (`_handle_whitelist_reset`).
   - **Thẻ xác minh thành viên V2:** Xây dựng bằng `BaseV2LayoutView` và `Container` màu thành công (`V2Palette.SUCCESS`), kèm nút xác minh bền vững.
   - **Bản địa hóa song ngữ:** Đồng bộ 100% key giữa `bot/locales/vi.json` và `en.json` (1.169 keys).

4. **Kết quả kiểm thử & Chất lượng mã nguồn:**
   - **Unit Tests:** **89/89 tests vượt qua 100%** (chạy trong ~20s qua Python `unittest`):
     - `tests/test_verify_start.py`: 12 tests kiểm tra toàn diện role validation, channel classification, Onboarding 350003 resilience, DynamicItem VerifyGateButton, Captcha modal, Greeter coordination, role strip exemptions, listeners, luồng lệnh `/start` & `/security-whitelist`, và `build_static_v2_notice` LayoutView edits.
     - `tests/test_discord.py`: 36 tests commands, moderation, slash sync global (cập nhật 65 commands).
     - `tests/test_ledger.py`: 5 tests.
     - `tests/test_v2_factory.py`: 5 tests.
     - `tests/test_v2_migration.py`: 4 tests.
     - `tests/test_emoji_helper.py`: 9 tests.
   - **Static Analysis:**
     - `ruff check bot tests`: All checks passed! (0 issues).
     - `mypy bot`: Success: no issues found in 54 source files!
     - `compileall -q bot tests`: 0 errors.

### Mốc sửa lỗi: Khắc phục triệt để lỗi HTTP 400 (50035) khi chỉnh sửa tin nhắn Components V2

1. **Nguyên nhân cốt lõi (Root Cause):**
   - Các tin nhắn ban đầu của `/start` và `/security-whitelist` được gửi dưới dạng Discord Components V2 (`LayoutView` mang flag `MessageFlags.IS_COMPONENTS_V2`).
   - Discord API sẽ từ chối và bắn mã lỗi `HTTP 400 (error code: 50035)` nếu gọi `edit_message` hoặc `edit_original_response` với tham số văn bản cổ điển `content=...` hoặc `view=None`.

2. **Giải pháp kiến trúc:**
   - Xây dựng helper chuẩn `build_static_v2_notice(text: str, accent_color: int = ...) -> discord.ui.LayoutView` trong `bot/ui/verify_start_v2.py`. Helper này trả về một `LayoutView` phi tương tác bao bọc `Container` và `TextDisplay`, đảm bảo 100% tuân thủ giao thức Components V2.
   - Quét và thay thế toàn bộ các lời gọi `edit_message(...)` và `edit_original_response(...)` kèm `content=` tại:
     - `VerifyStartSetupView.on_cancel_click`: thay thế bằng `view=build_static_v2_notice(msg, accent_color=V2Palette.DANGER)`.
     - `VerifyStart._handle_start_confirm` (báo lỗi dữ liệu không hợp lệ & báo kích hoạt thành công): thay thế bằng `view=build_static_v2_notice(...)`.
     - `VerifyStart._handle_whitelist_reset` (thông báo đặt lại thành công): thay thế bằng `view=build_static_v2_notice(...)`.
   - Bổ sung 2 unit test xác thực chuyên sâu trong `tests/test_verify_start.py` (`test_build_static_v2_notice_returns_layout_view` và `test_on_cancel_click_uses_layout_view`), nâng tổng số test lên 89 tests và đạt tỷ lệ vượt qua 100%.
