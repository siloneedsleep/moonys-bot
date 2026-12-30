<div align="center">

# Moonys Bot

**Bot Discord Đa Năng: Bảo Vệ Máy Chủ, Kinh Tế MoonCoin, Cộng Đồng & Voice AI**

[![English](https://img.shields.io/badge/Lang-English-1F2330?style=for-the-badge)](README.md)
[![Tiếng Việt](https://img.shields.io/badge/Ngôn_ngữ-Tiếng_Việt-B8A9FF?style=for-the-badge)](README.vi.md)

<br />

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.6%2B-5865F2?style=flat-square&logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![MongoDB](https://img.shields.io/badge/MongoDB-Motor-47A248?style=flat-square&logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![SQLite](https://img.shields.io/badge/SQLite-aiosqlite-003B57?style=flat-square&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Gemini AI](https://img.shields.io/badge/Google-Gemini_AI-8E75B2?style=flat-square&logo=googlegemini&logoColor=white)](https://ai.google.dev/)
[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg?style=flat-square)](LICENSE)

*Bảo vệ máy chủ, kinh tế MoonCoin, kết hôn & nhà chung, cấp độ thành viên, sự kiện theo mùa và Voice AI đa phương thức — vận hành ổn định với giao dịch nguyên tử trên SQLite / MongoDB.*

[Tính năng](#-các-phân-hệ-chính) • [Kiến trúc](#-kiến-trúc-hệ-thống) • [Cài đặt nhanh](#-cài-đặt-nhanh) • [Biến môi trường](#%EF%B8%8F-biến-môi-trường) • [Danh sách lệnh](#-danh-sách-lệnh-tiêu-biểu) • [Kiểm thử](#-kiểm-thử) • [Giấy phép](#-giấy-phép)

</div>

---

## ✨ Tổng quan

**Moonys Bot** là bot Discord dạng mô-đun (50+ cogs) xây dựng trên `discord.py`, đóng vai trò lõi cho hệ sinh thái **Moonys**. Mỗi máy chủ có cấu hình, sổ cái kinh tế, hồ sơ xử lý vi phạm và bản chụp khôi phục Panic hoàn toàn độc lập, đồng thời đồng bộ trực tiếp với [Moonys Web Hub](https://www.siloneedsleep.xyz/moonys).

## 🧩 Các phân hệ chính

| Phân hệ | Tính năng nổi bật |
| :--- | :--- |
| **Bảo vệ & Chống Nuke** | Anti-Raid, Anti-Nuke, Anti-Scam quét kênh Honeypot & tin nhắn chuyển tiếp, `/panic` & `/unpanic` lưu/khôi phục toàn bộ phân quyền, `/quarantine` cách ly kèm luồng thẩm vấn riêng và nút kháng cáo qua DM bền vững sau khi khởi động lại. |
| **Kinh tế MoonCoin** | Sổ cái giao dịch nguyên tử (`/bal`, `/daily`, `/work`, `/hunt`, `/shop`, `/buy`, `/rob`, `/leaderboard`), Gacha, Mini-game, Vay vốn, Nhiệm vụ và tự động cộng thưởng donate qua SePay (`mdonate`). |
| **Kết hôn & Nhà chung** | `/marry`, `/love`, quỹ chung `/couple-bank`, nâng cấp `/home` (+5% thưởng daily & work mỗi cấp cho cả hai) và chia tài sản minh bạch khi `/divorce`. |
| **Cấp độ & Booster** | Hệ thống XP chat/voice độc lập, thẻ hạng Pillow tùy biến màu `/rank` & `/rankcard` (`#RRGGBB`), `/levels`, `/levelconfig`, tự động trao role thưởng và `/booster setup` chống trùng sự kiện boost. |
| **Voice & Gemini AI** | **Moonys Voice AI** đa phương thức (`discord-ext-voice-recv` + `edge-tts` + Gemini Audio hỗ trợ xoay vòng nhiều API key), trợ lý `/ask`, theo dõi cập nhật `/update` soạn bởi AI, Temp Voice và treo Voice 24/7. |
| **Cộng đồng & Sự kiện** | Confession ẩn danh, Giveaway, Ticket, Sinh nhật, Bình chọn ẩn danh xác thực HMAC (`/vote`), Auto-Responder, Chọn Role, cùng chuỗi sự kiện **Tết** & **Mùa Đông**. |
| **Đồng bộ Web Hub** | Đồng bộ dữ liệu thời gian thực với Moonys Dashboard (Moonys Pulse, Mini-App Arcade, gói Playground / Silo Zone, nhật ký kiểm toán). |

## 🏗️ Kiến trúc hệ thống

```mermaid
flowchart LR
    Discord["Discord Gateway & Voice (DAVE E2EE)"] <--> Core["Moonys Bot Core (discord.py 2.6+)"]
    Core --> Cogs["50+ Cogs Mô-đun"]
    Cogs --> DB[("MongoDB (Motor) / SQLite (aiosqlite)")]
    Cogs --> AI["Google Gemini AI + Key Pool"]
    Cogs --> Audio["Edge TTS / yt-dlp / FFmpeg"]
    DB <--> Web["Moonys Web Hub & Dashboard"]
```

## 🚀 Cài đặt nhanh

### Yêu cầu hệ thống
- **Python 3.11+** (khuyến nghị 3.11 hoặc 3.12)
- Bot Token từ [Discord Developer Portal](https://discord.com/developers/applications) đã bật **Server Members Intent** và **Message Content Intent**
- Phạm vi mời bot: `bot` và `applications.commands`

### Cài đặt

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

### Khởi chạy Bot
Điền `DISCORD_TOKEN` (và tùy chọn `MONGO_URI` / `GEMINI_API_KEY`) vào `.env`, sau đó chạy:

```bash
# Linux / macOS
.venv/bin/python -m bot.main

# Windows
.\.venv\Scripts\python.exe -m bot.main
```

> **Lưu ý:** Chỉ chạy một tiến trình cho mỗi token bot.

### Cơ chế lưu trữ kép (SQLite & MongoDB)

| Cơ sở dữ liệu | Cấu hình & Hoạt động |
| :--- | :--- |
| **SQLite** *(Mặc định)* | Để trống `MONGO_URI` và đặt `SQLITE_PATH` tới ổ đĩa lưu trữ bền vững (mặc định: `data/moonys.sqlite3`). |
| **MongoDB** *(Production)* | Đặt `MONGO_URI` (Atlas cluster, replica set hoặc sharded cluster) và `MONGO_DATABASE`. Giao dịch đa tài liệu bảo đảm ví tiền và tài sản hộ gia đình được ghi đồng bộ. Bot dừng khởi động nếu kết nối lỗi để tránh chuyển nhầm sổ cái. |

## ⚙️ Biến môi trường

| Biến | Bắt buộc | Mô tả |
| :--- | :---: | :--- |
| `DISCORD_TOKEN` | Có | Token bot Discord lấy từ Developer Portal. |
| `COMMAND_PREFIX` | Không | Tiền tố lệnh (mặc định: `m!`, hỗ trợ thêm dạng gọn `m`). |
| `MONGO_URI` | Không | Chuỗi kết nối MongoDB. Để trống nếu dùng SQLite. |
| `MONGO_DATABASE` | Không | Tên cơ sở dữ liệu MongoDB (mặc định: `moonys`). |
| `SQLITE_PATH` | Không | Đường dẫn file SQLite cục bộ (mặc định: `data/moonys.sqlite3`). |
| `DEV_GUILD_ID` | Không | ID máy chủ dùng để đồng bộ slash command tức thì. |
| `OWNER_ID` | Không | Discord User ID có quyền Owner BOT (Cấp 1). |
| `GEMINI_API_KEY` | Không | Khóa API Google Gemini cho `/ask`, `/update` và Voice AI. |
| `GEMINI_KEYS_FILE` | Không | File danh sách nhiều Gemini API key xoay vòng (xem `gemini_keys.example.txt`). |
| `GEMINI_MODEL` / `VOICE_AI_MODEL` | Không | Ghi đè model văn bản, thông báo cập nhật hoặc Voice AI đa phương thức. |
| `VOTE_ANONYMOUS_SECRET` | Không | Chuỗi bí mật cố định để băm HMAC phiếu ẩn danh (mặc định dùng `DISCORD_TOKEN`). |
| `SEPAY_*` / `DONATE_*` | Không | Thông tin ngân hàng, role thưởng và ngưỡng VND tối thiểu cho SePay Donate. |

Xem đầy đủ tại [`.env.example`](.env.example).

## 🛡️ Thiết lập máy chủ & Phân quyền

1. Quản trị viên mở **`/setup`** để cấu hình kênh Honeypot, nhật ký bảo mật, cảnh báo Staff, kênh thẩm vấn, role Cách ly và role Staff.
2. Đặt **role của Moonys Bot nằm trên** các role mà bot cần quản lý.
3. Cấp các quyền cần thiết:
   - **Bảo mật lõi:** `View Audit Log`, `Manage Server`, `Manage Channels`, `Manage Roles`, `Ban Members`, `Moderate Members`, `Manage Messages`
   - **Tin nhắn & Cách ly:** `View Channel`, `Read Message History`, `Send Messages`, `Embed Links`, `Create Private Threads`, `Manage Threads`, `Send Messages in Threads`
4. Đặt kênh nhật ký bảo mật và cảnh báo ở khu vực chỉ Staff thấy. Chọn kênh văn bản thường làm kênh gốc cho luồng thẩm vấn.

## 📜 Danh sách lệnh tiêu biểu

| Khu vực | Lệnh Slash / Prefix |
| :--- | :--- |
| **Bảo mật** | `/setup`, `/antiraid`, `/panic [reason]`, `/unpanic`, `/quarantine <member> [reason]`, `/unquarantine <member>` |
| **MoonCoin** | `/bal`, `/daily`, `/work`, `/hunt`, `/shop`, `/buy`, `/rob`, `/coinflip`, `/leaderboard` |
| **Kết hôn** | `/marry`, `/love`, `/couple-bank`, `/home`, `/divorce` |
| **Cấp độ & Booster** | `/rank [member]`, `/rankcard <#RRGGBB>`, `/levels [page]`, `/levelconfig`, `/leveladmin`, `/booster setup`, `/boosters` |
| **Bình chọn & Cập nhật** | `/vote create\|list\|end\|delete`, `/update start\|finish\|cancel` |
| **Giải trí & Cộng đồng** | `/fun quest\|checklist\|my\|pray\|curse`, `/confess`, `/giveaway`, `/ticket`, `/ask` |

> Hầu hết lệnh đều hỗ trợ song song Slash (`/`) và Prefix (`m!` / `m`). Riêng `/setup` chỉ dùng qua Slash.

## 📁 Cấu trúc thư mục

```text
moonys-bot/
├── bot/
│   ├── main.py          # Điểm khởi chạy, vòng đời bot & nạp cogs
│   ├── config.py        # Đọc và kiểm tra biến môi trường
│   ├── cogs/            # 50+ cogs tính năng (bảo mật, kinh tế, AI, sự kiện...)
│   ├── database/        # Lớp lưu trữ giao dịch kép SQLite / MongoDB
│   ├── economy/         # Động cơ sổ cái MoonCoin & tính thưởng
│   ├── services/        # Tích hợp Gemini AI, TTS, SePay & dịch vụ ngoài
│   ├── ui/              # Persistent Views, Modals & thẻ hạng Pillow
│   ├── locales/         # Chuỗi bản địa hóa
│   └── utils/           # Hàm tiện ích & kiểm tra quyền dùng chung
├── tests/               # Bộ kiểm thử tự động unittest (SQLite & MongoDB)
├── .env.example         # Mẫu cấu hình biến môi trường
├── requirements.txt     # Thư viện Python phụ thuộc
├── LICENSE              # Giấy phép GNU General Public License v3.0
├── README.md            # Tài liệu tiếng Anh
└── README.vi.md         # Tài liệu tiếng Việt
```

## 🧪 Kiểm thử

Chạy toàn bộ bộ test bằng cơ sở dữ liệu SQLite tạm và phản hồi Discord giả lập:

```bash
python -m unittest discover -s tests -v
```

Để chạy thêm bộ test giao dịch sổ cái trên MongoDB replica set, đặt biến `MOONYS_TEST_MONGO_URI` (mỗi test tự tạo và xóa database riêng).

## 📄 Giấy phép

Dự án được phát hành theo **Giấy phép Công cộng GNU phiên bản 3.0 (GNU GPL v3.0)** — xem toàn văn điều khoản tại file [LICENSE](LICENSE).

---

<div align="center">
  Phát triển bởi <a href="https://github.com/siloneedsleep">siloneedsleep</a> • <a href="https://www.siloneedsleep.xyz/moonys">Moonys Hub</a>
</div>
