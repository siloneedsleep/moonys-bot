# Đưa Moonys Dashboard lên Vercel

Dashboard là project riêng; website chính tiếp tục thuộc project `portfolio`. Tệp [vercel-root-rewrite.example.json](vercel-root-rewrite.example.json) là mẫu cho website chính, không phải cấu hình tự thay đổi website đang chạy.

## 1. Chuẩn bị bot và MongoDB

1. Triển khai phiên bản bot trong repo này, gồm `bot/services/dashboard_sync.py`, rồi khởi động lại bot. Bot phải kết nối cùng MongoDB với dashboard; worker chỉ hoạt động với MongoDB, không hoạt động với SQLite.
2. Dùng MongoDB Atlas/replica set hỗ trợ transaction; tài khoản database cần quyền đọc, ghi và tạo index cho database Moonys. Đảm bảo chính sách truy cập Atlas cho phép kết nối từ hạ tầng Vercel.
3. Sao lưu database và lưu riêng thông tin kết nối. Không đưa `.env.local`, mật khẩu hoặc khóa vào Git.

## 2. Tạo project dashboard

1. Đưa mã nguồn dashboard lên Git theo quy trình của repo. Trong Vercel, tạo một project Next.js từ repo đó và chọn **Root Directory** là `moonys-dashboard`. Các lệnh build và output có thể để Vercel tự phát hiện. Đặt Node.js 20.9 trở lên.
2. Tại **Settings → Environment Variables**, thêm các biến cho môi trường Production:

   | Biến | Giá trị |
   | --- | --- |
   | `MONGO_URI` | URI MongoDB Atlas đang dùng cho bot, giữ bí mật. |
   | `MONGO_DB_NAME` | Tên database đang dùng trong `MONGO_DATABASE` của bot; mặc định `moonys`. |
   | `DASHBOARD_SESSION_SECRET` | Một chuỗi ngẫu nhiên riêng, ít nhất 32 byte. |
   | `DASHBOARD_INITIAL_ADMIN_PASSWORD` | Mật khẩu riêng ít nhất 12 ký tự, dùng khi tạo tài khoản đầu tiên. |
   | `DASHBOARD_PUBLIC_ORIGIN` | `https://siloneedsleep.xyz` |

   Có thể tạo khóa ngẫu nhiên bằng `node -e "console.log(require('node:crypto').randomBytes(32).toString('hex'))"`. Không dùng khóa hoặc mật khẩu ví dụ làm thông tin thật. Tài khoản đầu tiên có tên `Admin`; ứng dụng chỉ khởi tạo khi chưa có tài khoản nào. Sau khi đăng nhập và đổi mật khẩu, có thể xóa biến `DASHBOARD_INITIAL_ADMIN_PASSWORD` rồi deploy lại.
3. Deploy project và ghi lại URL production thực tế, ví dụ `https://TEN-PROJECT.vercel.app`. Kiểm tra `/moonys/login` và `/moonys/api/health` trên URL đó. Nếu deployment được Vercel bảo vệ, cần cấu hình quyền truy cập phù hợp cho kết nối từ website chính.

## 3. Gắn vào website chính

Trong project Vercel đang phục vụ `siloneedsleep.xyz`, thêm rewrite trong tệp cấu hình của **website chính**; giữ nguyên các quy tắc sẵn có. Thay hostname ví dụ bằng URL dashboard thực tế:

```json
{
  "rewrites": [
    {
      "source": "/moonys/:path*",
      "destination": "https://TEN-PROJECT.vercel.app/moonys/:path*"
    }
  ]
}
```

Deploy lại website chính rồi kiểm tra `https://siloneedsleep.xyz/moonys/login`, đăng nhập, mở một server, sửa một mục không nhạy cảm và xác nhận bot nhận thay đổi. Kiểm tra thêm nhật ký web và khả năng đăng xuất. Rewrite chỉ được thêm sau khi URL dashboard đã được xác nhận; không trỏ tên miền chính sang project dashboard.

## 4. Nếu không kết nối được

- `/moonys/api/health` trả 503: kiểm tra URI, tên database, quyền truy cập mạng Atlas và trạng thái replica set.
- Lỗi giao dịch: đảm bảo MongoDB là replica set hoặc Atlas, không phải server standalone.
- Lưu web thành công nhưng bot chưa cập nhật: kiểm tra bot đang chạy cùng database, có phiên bản worker mới và quyền truy cập collection `dashboard_change_revisions`/`dashboard_jobs`.
- Lỗi 403 sau rewrite: kiểm tra `DASHBOARD_PUBLIC_ORIGIN` đúng chính xác `https://siloneedsleep.xyz` và deploy lại project dashboard.
