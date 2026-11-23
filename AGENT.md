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
| Cấu hình hoặc dữ liệu lưu theo server | [models.py](bot/database/models.py), [adapter.py](bot/database/adapter.py) | Repository cung cấp cùng một giao diện cho SQLite và MongoDB, gồm cấu hình máy chủ, sổ giao dịch, snapshot và hồ sơ điều hành. |
| Quyền gọi lệnh, lỗi và phản hồi | [checks.py](bot/utils/checks.py), [discord_io.py](bot/utils/discord_io.py), [embed_factory.py](bot/utils/embed_factory.py) | Dùng `MoonCog`, decorator `hybrid`, hàm kiểm tra quyền và các hàm gọi Discord dùng chung. Embed có màu theo ngữ cảnh, footer và timestamp. |
| Panel quản trị và nút tương tác | [setup.py](bot/cogs/setup.py), [setup_v2.py](bot/ui/setup_v2.py), [views.py](bot/ui/views.py) | Setup dùng `LayoutView` và `Container`. Nút giao dịch kiểm tra người được phép bấm. Nút xử lý sự cố mang ID server và vụ việc để dùng tiếp sau khi khởi động lại. |
| Raid, anti-nuke, panic | [security.py](bot/cogs/security.py), [security_helpers.py](bot/utils/security_helpers.py), [lockdown.py](bot/services/lockdown.py) | Theo dõi lượt vào, đối chiếu audit log, kiểm tra thứ bậc role và lưu hoặc khôi phục quyền. |
| Bẫy scam và phòng cách ly | [antiscam.py](bot/cogs/antiscam.py), [quarantine.py](bot/cogs/quarantine.py) | Phân loại tin nhắn, nhận kháng nghị, lưu role gốc, quản lý private thread và quyết định của staff. |
| Tiền và hôn nhân | [economy.py](bot/cogs/economy.py), [marriage.py](bot/cogs/marriage.py), [ledger.py](bot/services/ledger.py) | Cog nhận lệnh và dựng tương tác. Ledger sở hữu giá, phần thưởng, cooldown và giao dịch nhiều tài khoản. |

Ví dụ, khi sửa `/couple-bank withdraw`, bắt đầu ở `marriage.py` để xem tham số, rồi theo lệnh đến `Ledger.household`. Kiểm tra tư cách thành viên, số dư ngân hàng và cập nhật ví trong cùng giao dịch. Nếu hai người rút cùng lúc, tổng tiền đã rút phải nằm trong số dư ban đầu. Callback giao dịch MongoDB có thể chạy lại, vì vậy hãy gửi phản hồi Discord sau khi giao dịch hoàn tất.

## Lệnh và hành vi cần giữ

Bảng dưới liệt kê các nhóm lệnh chính. `/setup` là lệnh slash. Lệnh hybrid hỗ trợ prefix mặc định `m!` và prefix gọn `m`, ví dụ `m!antiraid` hoặc `mantiraid`.

| Nhóm | Lệnh | Chi tiết vận hành |
| --- | --- | --- |
| Thiết lập | `/setup` | Chỉ admin mở panel riêng tư. Chọn hoặc tạo honeypot, chọn kênh log, cảnh báo, phòng cách ly, role cách ly, role staff và role miễn anti-nuke. Cấu hình bộ lọc tối đa 25 kênh, bật tắt module và chỉnh ngưỡng phát hiện. |
| Bảo vệ | `/antiraid`, `/panic [reason]`, `/unpanic` | Chủ server hoặc Owner BOT quản lý chế độ bảo vệ và khóa khẩn cấp. |
| Cách ly | `/quarantine <member> [reason]`, `/unquarantine <member>` | Staff cách ly và phục hồi vai trò trong giới hạn thứ bậc Discord. |
| Kiếm tiền | `/bal`, `/daily`, `/work`, `/hunt` | Daily tính streak theo ngày UTC. Work có bậc nghề và cooldown 30 phút. Hunt có vật phẩm rơi và cooldown 15 phút. |
| Tiêu và chơi | `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` | Shop bán nhẫn, bùa may mắn, khiên chặn một lần cướp và role màu cá nhân. Rob có rủi ro và cooldown một giờ. Coinflip chọn mặt bằng nút. Bảng xếp hạng chuyển giữa số dư cá nhân và điểm tình cảm của cặp đôi. |
| Đời sống cặp đôi | `/marry`, `/love`, `/couple-bank`, `/home`, `/divorce` | Nhẫn giá 500 MoonCoin, được tiêu khi người nhận đồng ý. Mỗi cặp dùng love một lần mỗi ngày UTC. Ngân hàng chung cho phép nộp và rút. Nhà có 5 bậc, mỗi bậc cộng 5% vào daily và work của cả hai. Ly hôn có bước xác nhận, thu phí 20% làm tròn lên rồi chia phần còn lại. |

Mọi lệnh kinh tế và hôn nhân mang nhãn `ECONOMY` hoặc `MARRIAGE` ở cả hai cách gọi. Thread kế thừa bộ lọc của kênh cha. Admin được bỏ qua bộ lọc kênh, còn công tắc tắt module áp dụng với mọi người. Khi chặn slash command, bot trả Embed riêng tư chỉ kênh được phép nếu có. Với prefix, bot xóa tin gọi lệnh và tự xóa cảnh báo sau 5 giây.

## Vận hành bảo mật

- **Phạm vi.** `python -m bot.main` khởi động một bot. Lệnh slash chỉ đồng bộ vào `1363104385135153192`. Giữ Server Members Intent, Message Content Intent và quyền Xem Audit Log. Bot cần Quản lý Kênh, Quản lý Máy chủ, Quản lý Vai trò, Đuổi thành viên và Điều hành thành viên cho các hành động tự động tương ứng. Đặt role bot trên các role cần quản lý.
- **Cấu hình.** Chủ server hoặc Owner BOT mở `/antiraid`, bật tắt từng lớp, sửa ngưỡng, chọn kênh log/cảnh báo và chọn role, người hoặc bot để đổi trạng thái tin cậy. Chủ server, Owner BOT, bot chính và tài khoản thuộc danh sách tin cậy được miễn các xử lý tương ứng.
- **Raid Mode.** Cửa sổ lượt vào kích hoạt khi chạm ngưỡng. Bot gửi cảnh báo rồi áp dụng snapshot panic trong 5 phút. Chỉ tài khoản dưới tuổi tối thiểu mới bị đuổi vì tham gia đợt raid. Hết hạn, bot thử khôi phục một lần. Snapshot ghi thời hạn để xử lý sau khi khởi động lại.
- **Anti-Nuke.** Audit Log xác định thủ phạm và đối tượng. ID audit loại sự kiện lặp giữa Gateway và các watcher. Khi tác nhân đạt ngưỡng 10 giây, bot gỡ role nguy hiểm có thể quản lý hoặc ban theo cấu hình. Người mời bot lạ phải được xác minh qua Audit Log trước khi bot xử lý. Ban/kick do bot chính thực hiện không khởi động Raid Mode.
- **Panic.** Lưu quyền chat/voice bị ảnh hưởng trước khi khóa các kênh công khai. Bỏ qua kênh Onboarding trả mã `350003`. `/unpanic` hoàn nguyên các cờ đã lưu. Các snapshot cũ có thể chứa quyền `@everyone` cấp máy chủ và vẫn khôi phục được. Nếu Discord từ chối một bước, snapshot được giữ để thử lại.
- **Cách ly.** `QuarantineSnapshot` dùng cùng bucket với hồ sơ `Case` cũ. Bot lưu các role có thể gỡ và quyền xem kênh trước khi thay đổi. `/unquarantine` trả role đã lưu và phục hồi đúng cờ quyền xem. Các vụ thẩm vấn private thread từ honeypot vẫn có thể xử lý qua bảng cũ hoặc lệnh gỡ cách ly.
- **Anti-Scam.** Tin nhắn thường và nội dung chuyển tiếp được kiểm tra phishing. Lời mời được đối chiếu qua metadata Discord. Filter xóa tin vi phạm của người ngoài Staff/danh sách tin cậy, sau đó timeout hoặc cách ly và ghi log. URL ngoài Discord được kiểm tra bằng nội dung tin nhắn, bot không tải các URL đó.

## Chạy và kiểm chứng

Dùng Python 3.11+ và cài [requirements.txt](requirements.txt). Repo đặt mức tối thiểu discord.py 2.6.4 để dùng Components V2. Sao chép [.env.example](.env.example) thành `.env` cho lần thiết lập đầu. Giữ token và URI có mật khẩu ngoài Git.

| Biến | Tác dụng |
| --- | --- |
| `DISCORD_TOKEN` | Token để đăng nhập bot. Bật Server Members Intent và Message Content Intent trong Developer Portal. |
| `COMMAND_PREFIX` | Đổi prefix chính. Prefix gọn `m` vẫn hoạt động. Đích đồng bộ slash lấy từ `ALLOWED_GUILD_ID` trong `bot/config.py`. |
| `MONGO_URI`, `MONGO_DATABASE` | Chọn backend Motor. Giao dịch nhiều bản ghi cần replica set hoặc cụm sharded. Nếu URI đã đặt mà kết nối lỗi, bot dừng khởi động để bảo toàn sổ giao dịch. |
| `SQLITE_PATH` | Khi bỏ trống `MONGO_URI`, bot dùng aiosqlite. Đường dẫn mặc định là `data/moonys.sqlite3`. |

Từ gốc repo trên Windows, chạy test trước khi kết nối Discord. Dùng một tiến trình và token của Moonys BOT.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m bot.main
```

[test_discord.py](tests/test_discord.py) kiểm tra đăng ký lệnh, Components V2, middleware và các luồng moderation bằng API mô phỏng. [test_ledger.py](tests/test_ledger.py) kiểm tra giao dịch, truy cập đồng thời, rollback, cooldown và dữ liệu sau khi mở lại kết nối. Dùng `MOONYS_TEST_MONGO_URI` trỏ tới replica set kiểm thử để chạy lại phần ledger trên MongoDB.

**Mốc bàn giao ban đầu** là commit local `ba5a955`. Khi đó 15 test chạy thành công, 5 test ledger cũng qua trên MongoDB replica set thực, Ruff và mypy đều đạt. Các thao tác ban, DM, quyền kênh và hiển thị panel trong Discord thật vẫn cần kiểm chứng trên server thử nghiệm có token. Khi bàn giao bản sau, ghi kết quả của chính bản vừa sửa.
