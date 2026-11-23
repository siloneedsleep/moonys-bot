# Làm việc trên Moonys BOT

Moonys là bot Discord có ba phần dùng chung dữ liệu theo từng server. BotGuard bảo vệ server, MoonCoin quản lý ví cá nhân, còn hệ thống hôn nhân liên kết hai ví với một hộ gia đình. Ví dụ, khi một người nâng cấp nhà, tiền được trừ từ ngân hàng chung và cả hai người đều được cộng thưởng ở lần `/daily` hoặc `/work` tiếp theo.

Repo đích là [siloneedsleep/moonys-bot](https://github.com/siloneedsleep/moonys-bot). Hướng dẫn này dành cho người hoặc agent tiếp tục phát triển Moonys. [README.md](README.md) hướng dẫn cài bot và cấp quyền trên Discord.

## Cách phối hợp với chủ dự án

- **Khi nhận một brief, hãy triển khai trọn luồng.** Chủ dự án yêu cầu mã nguồn đầy đủ, có thể chạy được. Ví dụ, thêm một vật phẩm vào shop bao gồm hiển thị giá, kiểm tra số dư, ghi giao dịch, áp dụng hiệu ứng và trả kết quả cho người chơi. Một nút bấm chưa có xử lý vẫn là việc đang dở.
- **Giữ đúng các quyết định đã chốt trong brief.** Moonys dùng Python async, Cog theo tính năng, Components V2 cho setup, EmbedFactory cho các phản hồi khác và hai backend lưu trữ. Tên lệnh, quyền được bấm nút và thời điểm trừ tiền đều là một phần hành vi người dùng nhìn thấy.
- **Viết code để lần sau còn sửa được.** Dùng type hint, theo PEP 8, đặt tên nói rõ ý nghĩa. Tái sử dụng factory, decorator, Cog cơ sở và service hiện có. Chỉ viết chú thích khi cần giải thích một quyết định khó suy ra từ code, chẳng hạn vì sao phải lưu snapshot trước khi gọi Discord.
- **Khi bàn giao, nói cụ thể bằng tiếng Việt.** Nêu phần đã làm, file cần mở và kết quả đã kiểm tra. Phân biệt test bằng Discord mô phỏng với thao tác đã thử trên server thật. Nếu công việc liên quan GitHub, ghi rõ trạng thái commit local, push hay triển khai. Đây là cách bàn giao cho Moonys dựa trên brief và trao đổi của dự án.

## Từ lệnh Discord đến dữ liệu

| Khi cần sửa | Mở file | Trách nhiệm |
| --- | --- | --- |
| Khởi động, nạp Cog, đồng bộ lệnh, tắt bot | [main.py](bot/main.py), [config.py](bot/config.py) | Khởi tạo repository và ledger, tìm module trong `bot.cogs`, đăng ký nút quản trị bền vững, gắn middleware, đóng kết nối khi thoát. |
| Cấu hình hoặc dữ liệu lưu theo server | [models.py](bot/database/models.py), [adapter.py](bot/database/adapter.py) | Repository cung cấp cùng một giao diện cho SQLite và MongoDB, gồm cấu hình máy chủ, sổ giao dịch, snapshot, hồ sơ điều hành và bản ghi xác minh OAuth. |
| Quyền gọi lệnh, lỗi và phản hồi | [checks.py](bot/utils/checks.py), [discord_io.py](bot/utils/discord_io.py), [embed_factory.py](bot/utils/embed_factory.py) | Dùng `MoonCog`, decorator `hybrid`, hàm kiểm tra quyền và các hàm gọi Discord dùng chung. Embed có màu theo ngữ cảnh, footer và timestamp. |
| Panel quản trị và nút tương tác | [setup.py](bot/cogs/setup.py), [setup_v2.py](bot/ui/setup_v2.py), [views.py](bot/ui/views.py) | Setup dùng `LayoutView` và `Container`. Nút giao dịch kiểm tra người được phép bấm. Nút xử lý sự cố mang ID server và vụ việc để dùng tiếp sau khi khởi động lại. |
| Raid, anti-nuke, panic | [security.py](bot/cogs/security.py), [security_helpers.py](bot/utils/security_helpers.py), [lockdown.py](bot/services/lockdown.py) | Theo dõi lượt vào, đối chiếu audit log, kiểm tra thứ bậc role và lưu hoặc khôi phục quyền. |
| Bẫy scam và phòng cách ly | [antiscam.py](bot/cogs/antiscam.py), [quarantine.py](bot/cogs/quarantine.py) | Phân loại tin nhắn, nhận kháng nghị, lưu role gốc, quản lý private thread và quyết định của staff. |
| Sao chép role | [role_copy.py](bot/cogs/role_copy.py), [bộ lập kế hoạch và thực thi](bot/services/role_copy.py), [bảng Components V2](bot/ui/role_copy_v2.py) | Kiểm tra Owner BOT, xem trước, xác nhận, theo dõi tiến độ và dừng thao tác. |
| Xác minh thành viên | [security_bot.py](bot/security_bot.py), [security_verify.py](bot/cogs/security_verify.py), [oauth_server.py](bot/web/oauth_server.py) | Bot xác minh thứ hai xử lý `/start`, OAuth2, thống kê, blacklist và phục hồi thành viên. |
| Tiền và hôn nhân | [economy.py](bot/cogs/economy.py), [marriage.py](bot/cogs/marriage.py), [ledger.py](bot/services/ledger.py) | Cog nhận lệnh và dựng tương tác. Ledger sở hữu giá, phần thưởng, cooldown và giao dịch nhiều tài khoản. |

Ví dụ, khi sửa `/couple-bank withdraw`, bắt đầu ở `marriage.py` để xem tham số, rồi theo lệnh đến `Ledger.household`. Kiểm tra tư cách thành viên, số dư ngân hàng và cập nhật ví trong cùng giao dịch. Nếu hai người rút cùng lúc, tổng tiền đã rút phải nằm trong số dư ban đầu. Callback giao dịch MongoDB có thể chạy lại, vì vậy hãy gửi phản hồi Discord sau khi giao dịch hoàn tất.

## Lệnh và hành vi cần giữ

Bảng dưới liệt kê các nhóm lệnh chính. `/setup` là lệnh slash. Lệnh hybrid hỗ trợ prefix mặc định `m!` và prefix gọn `m`, ví dụ `m!copy_role` hoặc `mcopy_role`.

| Nhóm | Lệnh | Chi tiết vận hành |
| --- | --- | --- |
| Thiết lập | `/setup` | Chỉ admin mở panel riêng tư. Chọn hoặc tạo honeypot, chọn kênh log, cảnh báo, phòng cách ly, role cách ly, role staff và role miễn anti-nuke. Cấu hình bộ lọc tối đa 25 kênh, bật tắt module và chỉnh ngưỡng phát hiện. |
| Điều hành | `/panic on`, `/panic off`, `/quarantine` | Admin điều khiển panic. Staff mở và xử lý vụ cách ly trong giới hạn thứ bậc role của Discord. |
| Kiếm tiền | `/bal`, `/daily`, `/work`, `/hunt` | Daily tính streak theo ngày UTC. Work có bậc nghề và cooldown 30 phút. Hunt có vật phẩm rơi và cooldown 15 phút. |
| Tiêu và chơi | `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` | Shop bán nhẫn, bùa may mắn, khiên chặn một lần cướp và role màu cá nhân. Rob có rủi ro và cooldown một giờ. Coinflip chọn mặt bằng nút. Bảng xếp hạng chuyển giữa số dư cá nhân và điểm tình cảm của cặp đôi. |
| Đời sống cặp đôi | `/marry`, `/love`, `/couple-bank`, `/home`, `/divorce` | Nhẫn giá 500 MoonCoin, được tiêu khi người nhận đồng ý. Mỗi cặp dùng love một lần mỗi ngày UTC. Ngân hàng chung cho phép nộp và rút. Nhà có 5 bậc, mỗi bậc cộng 5% vào daily và work của cả hai. Ly hôn có bước xác nhận, thu phí 20% làm tròn lên rồi chia phần còn lại. |

Mọi lệnh kinh tế và hôn nhân mang nhãn `ECONOMY` hoặc `MARRIAGE` ở cả hai cách gọi. Thread kế thừa bộ lọc của kênh cha. Admin được bỏ qua bộ lọc kênh, còn công tắc tắt module áp dụng với mọi người. Khi chặn slash command, bot trả Embed riêng tư chỉ kênh được phép nếu có. Với prefix, bot xóa tin gọi lệnh và tự xóa cảnh báo sau 5 giây.

## Sao chép vai trò giữa hai máy chủ

- Owner BOT dùng `/copy_role source_guild_id [target_guild_id]` hoặc alias prefix `copyrole`, `cr`. Nếu bỏ ID đích, bot dùng server hiện tại. `/copy-roles` và các alias cũ mở cùng bảng. Moonys BOT phải có mặt ở cả hai server và có quyền Quản lý Vai trò ở server đích. Cog được nạp tự động từ `bot/main.py` và xuất hiện trong `/help` với nhãn `[Owner BOT]`.
- Bảng Components V2 giữ bản xem trước 5 phút. Bật hoặc tắt sao chép quyền, đồng bộ thứ bậc và icon. Bot bỏ qua `@everyone`, role managed, role có tags và tên trùng sau khi bỏ khoảng trắng đầu cuối và chuẩn hóa chữ hoa thường. Kế hoạch giới hạn ở 250 role toàn server. Khi bot thiếu Administrator, quyền sao chép là giao của quyền nguồn với quyền bot có tại đích. Tắt sao chép quyền sẽ tạo role chỉ có thuộc tính hiển thị.
- Chỉ tạo role sau khi xác nhận. Bot kiểm tra lại các role đích trước khi chạy, thêm từng role từ dưới lên và dàn thứ bậc trong các vị trí do chính role mới chiếm dưới role cao nhất của bot. Cả `/copy_role` và `/aio` dùng chung khóa theo server đích. Nút **Dừng ngay** giữ các role đã tạo. Lần chạy sau bỏ qua những tên đã có.
- Bảng tổng kết nêu số tạo mới, số bỏ qua, lỗi và số chưa xử lý. Với lỗi giới hạn tốc độ mà Discord trả về cho Cog, bot thử lại một lần khi thời gian chờ tối đa 25 giây. Có thể xem đầy đủ các tên và lỗi qua danh sách phân trang.

## Moonys Security và triển khai

- `python -m bot.main` khởi chạy bot chính. Khi cấu hình `SECURITY_BOT_TOKEN`, cùng tiến trình khởi chạy Moonys Security và web OAuth2. Hai bot dùng chung repository và khóa theo server. Đặt `SECURITY_CLIENT_ID` và `SECURITY_CLIENT_SECRET` của ứng dụng Security trong cấu hình host. Khóa TLS và token thuộc cấu hình riêng trên host.
- `/start` là thiết lập xác minh một lần. Chủ server hoặc Owner BOT chọn role Member rồi xác nhận. Bot kiểm tra callback công khai trước khi khóa kênh chung và gỡ role Member hiện tại. OAuth cấp lại role sau xác minh. `/security-stats`, `/security-blacklist` và `/pull` hỗ trợ vận hành. Phục hồi OAuth chỉ áp dụng cho server mà người dùng đã đồng ý và giữ bước Membership Screening của Discord.
- Ngày 22/11/2026, bản tích hợp hai bot được tải trực tiếp lên VibeHost. Trong Developer Portal đã bật Server Members Intent cho Moonys Security và lưu `https://moonys.siloneedsleep.xyz/callback`. Cloudflare đặt proxy, Origin Rule về cổng `25003` và Full (strict) riêng cho hostname này. Chứng chỉ origin hết hạn ngày **22/11/2027**. Dùng `SECURITY_WEB_PORT`, `SECURITY_TLS_CERT` và `SECURITY_TLS_KEY` để cấu hình listener trên host.
- Khi bàn giao bản triển khai ngày 22/11/2026, cả hai gateway đã kết nối. `/health` trả 200 và callback thiếu mã trả 400 đúng dự kiến. Kiểm thử lúc đó dùng SQLite và Discord mô phỏng. Việc xác minh bằng tài khoản Discord và áp dụng `/start` trong server thật cần được kiểm chứng riêng.

## Những tình huống dễ làm sai

- **Raid và anti-nuke dùng hai tín hiệu riêng.** Mặc định, lượt vào thứ 9 trong 15 giây kích hoạt panic. Tài khoản dưới 7 ngày tuổi hoặc thiếu avatar bị đánh dấu. Khi có cả hai dấu hiệu và server đã cấu hình phòng cùng role, bot có thể mở vụ cách ly. Anti-nuke đối chiếu người thực hiện trong audit log cho xóa kênh, xóa role, ban và thêm bot chưa xác minh. Mặc định, vượt 3 hành động trong 60 giây mới kích hoạt tước role bot có thể quản lý và báo chủ server. Quyền staff và quyền miễn anti-nuke dùng hai danh sách riêng.
- **Panic phải hoàn tác được sau khi bot dừng giữa chừng.** Lưu quyền gốc của `@everyone`, overwrite của các kênh, trạng thái đồng bộ với category và mức xác minh trước lần sửa đầu tiên. Khi khóa, hạn chế gửi tin, gửi trong thread, thả reaction, kết nối voice và tạo invite, rồi nâng xác minh lên mức cao nhất. Bot DM các admin là người thật kèm nút mở khóa và xem log. Nếu DM đóng, bot nhắc đúng người ở kênh staff alerts. Giữ snapshot khi cập nhật một kênh thất bại để lần thử lại còn quyền gốc.
- **Honeypot xử lý cả nội dung chuyển tiếp.** Kiểm tra nội dung ngoài và `message_snapshots` cho liên kết, tệp, nhắc toàn server và từ khóa như `mrbeast`, `nitro`, `steam`, `crypto`, `gift`, `airdrop`. Tin rủi ro cao của thành viên thuộc diện xử lý dẫn đến ban và dọn tin 24 giờ. Tin thường dẫn đến timeout 24 giờ và DM có form kháng nghị cho staff xét. Bot tạo lại kênh hoặc Embed cảnh báo đã bị xóa.
- **Quarantine lưu role trước khi thay role.** Người bị cách ly xem được kênh cha và chỉ trò chuyện trong private thread dành cho vụ việc. Bot mời người đó và các thành viên thuộc role staff đã chọn. Discord vẫn cho admin và người có quyền Manage Threads truy cập theo quyền nền tảng. Khi staff minh oan, khôi phục các role còn tồn tại và có thể gán. Khi xác nhận scam, ban và ghi bằng chứng. Cả hai luồng đều khóa và lưu trữ thread.
- **Thao tác Discord có thể thành công từng phần.** Kiểm tra quyền và thứ bậc role, xử lý `Forbidden`, `HTTPException` và giới hạn tần suất qua helper chung. Khi sửa callback như mở khóa, chấp nhận cầu hôn hay xác nhận ly hôn, kiểm tra lại người bấm và trạng thái hiện tại. Một nút từ vụ cũ phải hết hiệu lực với vụ mới.

## Chạy và kiểm chứng

Dùng Python 3.11+ và cài [requirements.txt](requirements.txt). Repo đặt mức tối thiểu discord.py 2.6.4 để dùng Components V2. Sao chép [.env.example](.env.example) thành `.env` cho lần thiết lập đầu. Giữ token và URI có mật khẩu ngoài Git.

| Biến | Tác dụng |
| --- | --- |
| `DISCORD_TOKEN` | Token để đăng nhập bot. Bật Server Members Intent và Message Content Intent trong Developer Portal. |
| `COMMAND_PREFIX` | Đổi prefix chính. Prefix gọn `m` vẫn hoạt động. Đích đồng bộ slash lấy từ `ALLOWED_GUILD_ID` trong `bot/config.py`. |
| `MONGO_URI`, `MONGO_DATABASE` | Chọn backend Motor. Giao dịch nhiều bản ghi cần replica set hoặc cụm sharded. Nếu URI đã đặt mà kết nối lỗi, bot dừng khởi động để bảo toàn sổ giao dịch. |
| `SQLITE_PATH` | Khi bỏ trống `MONGO_URI`, bot dùng aiosqlite. Đường dẫn mặc định là `data/moonys.sqlite3`. |

Từ gốc repo trên Windows, chạy test trước khi kết nối Discord. Dùng cùng lệnh khởi động cho cấu hình một hoặc hai bot.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m bot.main
```

[test_discord.py](tests/test_discord.py) kiểm tra đăng ký lệnh, Components V2, middleware và các luồng moderation bằng API mô phỏng. [test_ledger.py](tests/test_ledger.py) kiểm tra giao dịch, truy cập đồng thời, rollback, cooldown và dữ liệu sau khi mở lại kết nối. Dùng `MOONYS_TEST_MONGO_URI` trỏ tới replica set kiểm thử để chạy lại phần ledger trên MongoDB.

[test_role_copy.py](tests/test_role_copy.py) kiểm tra bộ lọc role, giới hạn, mặt nạ quyền, thứ bậc, quyền Owner BOT và các tình huống dừng hoặc gặp lỗi Discord bằng mô phỏng. Khi thử trực tiếp, chọn hai máy chủ thử nghiệm và kiểm tra bản xem trước trước khi xác nhận.

**Mốc bàn giao ban đầu** là commit local `ba5a955`. Khi đó 15 test chạy thành công, 5 test ledger cũng qua trên MongoDB replica set thực, Ruff và mypy đều đạt. Các thao tác ban, DM, quyền kênh và hiển thị panel trong Discord thật vẫn cần kiểm chứng trên server thử nghiệm có token. Khi bàn giao bản sau, ghi kết quả của chính bản vừa sửa.
