# Quản lý Odoo với systemd

Service dùng tài khoản Linux hiện tại, tự khởi động khi máy bật nhờ user linger và tự restart sau 5 giây nếu tiến trình lỗi. Dừng chủ động bằng `stop` sẽ không tự restart; service vẫn chạy lại ở lần boot tiếp theo.

```bash
cd /home/sangnk/addons_solar
git pull --ff-only && ./odoo-service.sh restart
./odoo-service.sh status
./odoo-service.sh logs
```

Lệnh restart nạp mã Python. Với thay đổi model, quyền hoặc dữ liệu XML, thực hiện phần [Nâng cấp addon](#nâng-cấp-addon).

Script giữ log tại `../odoo-19.0/.odoo-runtime/odoo.log`. Xem log quản lý tiến trình bằng `journalctl --user -u smartsolar-odoo.service`.

## Cài đặt trên máy có cùng cấu trúc thư mục

```bash
chmod +x odoo-service.sh
mkdir -p "$HOME/.config/systemd/user"
ln -s "$PWD/smartsolar-odoo.service" "$HOME/.config/systemd/user/smartsolar-odoo.service"
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now smartsolar-odoo.service
```

Nếu bật linger yêu cầu quyền quản trị, dùng `sudo loginctl enable-linger "$USER"`.

Unit mặc định tìm `~/addons_solar` và `~/odoo-19.0`. Cần chỉnh đường dẫn trong unit nếu cài ở nơi khác. Khi sửa unit, chạy `systemctl --user daemon-reload` trước khi restart.

Để tắt tự chạy khi boot: `systemctl --user disable smartsolar-odoo.service`.
Giới hạn restart: 10 lần khởi động trong 120 giây. Nếu service lỗi liên tục và chạm giới hạn, sửa lỗi rồi chạy `systemctl --user reset-failed smartsolar-odoo.service` và khởi động lại.

## Bộ nhận MQSolar liên tục

`smartsolar-listener.service` dùng cùng Python, cấu hình và database với Odoo,
nhưng chạy riêng: không mở HTTP và không chạy cron. Mỗi hệ thống có một kết nối
WebSocket, ping mỗi 20 giây, tự kết nối lại với thời gian chờ 1–30 giây. Nếu không
nhận được dữ liệu thiết bị trong 60 giây, bộ nhận sẽ mở lại kết nối. Danh sách
thiết bị/token được kiểm tra lại mỗi 30 giây.

Mỗi khung hợp lệ được phát qua Odoo Bus theo kênh của hệ thống.
Mẫu thô lưu theo tham số `smartsolar.raw_sample_seconds`, mặc định 10 giây
cho từng thiết bị. Listener kiểm tra lại nhịp lưu mỗi 5 giây khi có dữ liệu. Mẫu
mới ghi kèm nhịp lưu, mẫu cũ thiếu nhịp dùng `smartsolar.sync_interval_seconds`
(mặc định 60 giây). Mốc nhận được ghi tối đa mỗi 5 giây cho từng thiết bị.
Sau 10 giây thiếu khung, collector ghi log thiết bị mất dữ liệu và dashboard
đổi trạng thái riêng cho thiết bị đó. PostgreSQL advisory lock ngăn cron/manual hoặc một bộ nhận thứ hai
subscribe trùng hệ thống. Cron nhận WebSocket được tắt; cron tổng hợp giờ/ngày
và dọn raw vẫn hoạt động.

Sau khi nâng cấp module, cài và bật unit listener nếu máy chưa có dịch vụ này.

```bash
ln -s "$PWD/smartsolar-listener.service" "$HOME/.config/systemd/user/smartsolar-listener.service"
systemctl --user daemon-reload
systemctl --user enable --now smartsolar-listener.service
systemctl --user status smartsolar-listener.service
```

Log nhận dữ liệu: `../odoo-19.0/.odoo-runtime/listener.log`. Khi sửa code Python,
restart cả hai dịch vụ. Nếu cần quay lại nhịp cũ, dừng listener rồi kích hoạt lại
cron nhận WebSocket; giữ nguyên các cột metadata để không mất dữ liệu đã ghi.
## Nâng cấp addon

1. Sao lưu cơ sở dữ liệu và filestore. Dừng Odoo cùng các collector MQSolar và JK BMS đang chạy.
2. Cập nhật mã và nâng cấp các module **đã cài**. Chạy ví dụ dưới đây từ thư mục repo với đường dẫn phù hợp và thay `TEN_DATABASE` bằng cơ sở dữ liệu cần nâng cấp.

   ```bash
   ../odoo-19.0/venv/bin/python ../odoo-19.0/odoo-bin \
     -c ../odoo-19.0/odoo.conf -d TEN_DATABASE --no-http --stop-after-init \
     -u smartsolar,smartsolar_environment,smartsolar_dashboard,smartsolar_ai,smartsolar_ai_chat
   ```

3. Khởi động Odoo trước, rồi bật lại các collector đang dùng. Tải lại dashboard và kiểm tra dữ liệu realtime theo đúng hệ thống.
4. Kiểm tra tác vụ `SmartSolar: tổng hợp dữ liệu bản đồ nhiệt` và `SmartSolar AI: xử lý hàng đợi Discuss` nếu có cài module tương ứng. Lần tạo dữ liệu heatmap đầu tiên đọc lại cửa sổ hiện có. AI cần đủ giới hạn thời gian cron cho lượt phân tích của nhà cung cấp đang dùng.
