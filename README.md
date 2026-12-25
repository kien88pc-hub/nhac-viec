# Nhắc việc

Ứng dụng web quản lý nhắc việc cho cá nhân & công ty: tự động gửi email qua Gmail, đồng bộ thẳng lên **Google Calendar** của từng thành viên trong team, và tạo trang chi tiết riêng cho mỗi người để bấm **✔ Hoàn thành** (không cần đăng nhập).

## Tính năng chính
- **Giao 1 việc cho nhiều người:** Mỗi người nhận một link riêng (`/t/<token>`) để xem chi tiết, để lại ghi chú kết quả và bấm **✔ Hoàn thành**.
- **Tự động đồng bộ Google Calendar:** Tự tạo/cập nhật/đánh dấu `✔ [Đã xong]` trên Google Calendar của từng người nhận qua cầu nối Google Apps Script.
- **Lịch gửi email tự động:** Khi giao việc, nhắc trước hạn (15 phút – 1 tuần), khi đến hạn, nhắc lại khi quá hạn, lặp lại hằng ngày/tuần/tháng, và báo về admin khi có người hoàn thành.
- **Chạy cả Local lẫn Cloud (Vercel):** Ở local lưu vào `data.db` (SQLite); trên Vercel tự động đồng bộ bền vững với **Private Vercel Blob** và chạy lịch kiểm tra định kỳ qua **Vercel Schedules** (`/api/cron`).

## Chạy ở máy cá nhân (Local)

Bấm đúp `start.bat` (lần đầu sẽ tự tạo `.venv` và cài thư viện), rồi mở `http://localhost:5000` (mật khẩu mặc định: `admin`, đổi trong `.env`).

## Triển khai trực tuyến trên Vercel

1. Kết nối repo GitHub với Vercel (framework: **Flask**).
2. Gắn một **Private Vercel Blob** store vào project để lưu trữ cơ sở dữ liệu bền vững.
3. Khai báo các biến môi trường: `ADMIN_PASSWORD`, `ADMIN_EMAIL`, `SECRET_KEY`, `CRON_SECRET`, `SMTP_USER`, `SMTP_PASSWORD`, `GCAL_WEBHOOK_URL`, `GCAL_SECRET`, `TZ=Asia/Ho_Chi_Minh`.
