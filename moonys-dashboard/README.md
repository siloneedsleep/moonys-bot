# Moonys Control Center

Dashboard quản trị Moonys bằng Next.js, TypeScript và MongoDB, chạy tại đường dẫn `/moonys`. Giao diện có tổng quan, bảo mật, cấu hình server, thành viên và điểm, ticket/confession/sự kiện, tự động hóa và cài đặt tài khoản. Xem [README_VERCEL.md](README_VERCEL.md) để triển khai.

## Chạy trên máy

Yêu cầu Node.js 20.9 trở lên và MongoDB replica set hoặc MongoDB Atlas có transaction. Sao chép `.env.example` thành `.env.local`, điền `MONGO_URI` của bot, `MONGO_DB_NAME=moonys`, một `DASHBOARD_SESSION_SECRET` ngẫu nhiên dài ít nhất 32 byte và `DASHBOARD_INITIAL_ADMIN_PASSWORD` dài ít nhất 12 ký tự. Bỏ trống `DASHBOARD_PUBLIC_ORIGIN` khi thử trực tiếp trên localhost.

```powershell
npm install
npm run dev
```

Mở `http://localhost:3000/moonys/login`. Tài khoản đầu tiên tên `Admin` được tạo khi collection tài khoản hoàn toàn trống và mật khẩu khởi tạo được cấu hình. Không có mật khẩu hoặc khóa phiên mặc định. Sau lần đăng nhập đầu tiên, đổi mật khẩu trong Cài đặt và có thể xóa biến mật khẩu khởi tạo. Phiên của một tài khoản được thay thế khi tài khoản đó đăng nhập lần nữa.

## Dữ liệu và đồng bộ

Bot dùng tên biến `MONGO_DATABASE` (mặc định `moonys`); dashboard dùng `MONGO_DB_NAME` và phải trỏ đến cùng tên database. Collection chính là `records`, với `_id` dạng `bucket/guild/id` và nội dung trong `body`. Dashboard dùng BSON `Long` cho Discord ID và trả ID dưới dạng chuỗi. Các bucket được đọc gồm `config`, `wallet`, `couple`, `ticket_config`, `ticket_record`, `confession_config`, `confession_entry`, `giveaway`, `temp_voice_config`, `temp_voice_room`, `autoresponder`, `pick_role_panel`, `leveling_config`, `user_level_data` và `audit_log_config`.

Thay đổi cấu hình và số dư chạy trong MongoDB transaction cùng bản ghi `dashboard_audit_logs`. Khi sửa ví, `balance`, `wallet` và `score` được cập nhật đồng thời; các trường còn lại được giữ nguyên. `dashboard_change_revisions` thông báo cho tiến trình bot làm mới cache. Phê duyệt confession và thay đổi panel vai trò được đưa vào `dashboard_jobs` để bot thực hiện trên Discord trước khi xác nhận kết quả. Cần cập nhật và khởi động lại bot cùng phiên bản có `bot/services/dashboard_sync.py` để các thay đổi này được áp dụng. Nếu bot offline, yêu cầu vẫn nằm trong hàng đợi.

Các thiết lập có hiệu ứng trên quyền Discord, như bật/tắt cổng xác minh, vẫn thực hiện bằng lệnh Discord `/start` hoặc `/security-whitelist`. Bot không gửi nhật ký server đến kênh mà `@everyone` có thể xem. Dữ liệu hôn nhân hiện tại không lưu cấp nhẫn, nên dashboard không hiển thị giá trị suy đoán.

## Moonys Pulse

Trang tổng quan có Moonys Pulse: trạng thái booster và cấp độ, các bản cập nhật đang chạy, cùng số người tham gia bình chọn đang mở. Nhấn **Làm mới** để lấy ảnh chụp dữ liệu mới; tiến trình cập nhật là ước tính theo thời gian, không phải đo tiến độ triển khai. Dashboard chỉ trả về tổng số người tham gia, không trả danh tính hay nội dung phiếu bầu.

Từ Pulse, chọn **Cấu hình** để đến đúng bảng Booster hoặc Cấp độ. Chủ server/owner dashboard có thể chỉnh các mục này; staff chỉ xem. Thay đổi được kiểm tra và ghi cùng nhật ký trong transaction MongoDB. XP chat tối thiểu không thể lớn hơn tối đa, kể cả khi hai yêu cầu sửa cùng lúc. Thiết lập và cấp vai trò thưởng tiếp tục dùng `/levelconfig` trong Discord để bot kiểm tra thứ bậc và quyền vai trò.

## Kiểm tra

```powershell
npm run typecheck
npm run lint
npm test
npm run build
npm run test:integration
```

Kiểm thử tích hợp tự tạo MongoDB tạm và có thể tải MongoDB binary lần đầu. Nó chạy HTTP trên bản production vừa build, kiểm tra transaction, quyền và sự tương thích với repository Python trong `../bot`; cần `.venv` của bot để thực hiện bước cuối. Không cần MongoDB thật hoặc thông tin đăng nhập thật cho bộ test này.
