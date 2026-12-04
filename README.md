# addons_solar — Giám sát điện mặt trời trên Odoo 19

Bộ addon Odoo 19 để thu thập, tổng hợp và hiển thị dữ liệu điện mặt trời; đồng
thời cung cấp Tool Layer và trợ lý AI trong Discuss. LLM không truy cập trực tiếp
database và không tự sinh SQL: mọi số liệu phải đi qua các tool có schema rõ ràng.

```text
MQSolar → listener WebSocket ─┐
JK BMS  → collector BLE ──────┼→ Odoo/PostgreSQL → Dashboard
Open-Meteo → cron ────────────┘                 → AI Tool Layer → LLM → Discuss
```

## Các module

| Module | Vai trò | Phụ thuộc chính |
|---|---|---|
| `smartsolar` | Model hệ thống/thiết bị, dữ liệu MPPT và GTI, WebSocket, summary và cron dọn dữ liệu | `websocket-client` |
| `smartsolar_environment` | Thu thập và tổng hợp dữ liệu thời tiết từ Open-Meteo | `requests` |
| `smartsolar_dashboard` | Dashboard Owl, KPI, biểu đồ và trạng thái realtime qua `bus.bus` | `smartsolar` |
| `smartsolar_ai` | 13 công cụ phân tích dùng chung qua Python, REST, OpenAI function calling và MCP | `smartsolar` |
| `smartsolar_ai_chat` | Hàng đợi tác vụ và trợ lý SmartSolar AI trong hội thoại trực tiếp trên Discuss | `requests`, `smartsolar_ai`, `mail` |

`web_responsive` là addon giao diện độc lập được đặt cùng repo.

## Yêu cầu

- Odoo 19 và PostgreSQL theo yêu cầu của Odoo.
- Python package `websocket-client` và `requests` trong đúng môi trường chạy Odoo.
- Nếu dùng AI local: Ollama hoặc LM Studio và một model có native tool calling.

```bash
pip install websocket-client requests
```

## Cài đặt và nâng cấp

Thêm thư mục repo vào `addons_path`. Dùng cùng file cấu hình và môi trường Python của dịch vụ Odoo khi cài hoặc nâng cấp module.

```bash
odoo-bin -d <database> --stop-after-init \
  -i smartsolar,smartsolar_environment,smartsolar_dashboard,smartsolar_ai,smartsolar_ai_chat
```

Khi có thay đổi model, quyền, dữ liệu XML hoặc tài sản giao diện, nâng cấp các module đã cài bằng lệnh sau. Xem [trình tự dừng và khởi động lại dịch vụ](ODOO_SERVICE.md#nâng-cấp-addon).

```bash
odoo-bin -d <database> --stop-after-init \
  -u smartsolar,smartsolar_environment,smartsolar_dashboard,smartsolar_ai,smartsolar_ai_chat
```

Tên executable có thể là `odoo` thay cho `odoo-bin`, tùy cách cài đặt.

Sau khi nâng cấp, khởi động lại Odoo, collector MQSolar và collector BMS, rồi tải lại dashboard để dùng kênh realtime theo từng hệ thống. Người dùng nội bộ xem dữ liệu của công ty được phép. Quyền cấu hình thiết bị thuộc quản trị viên Odoo. Tài khoản dịch vụ BMS giữ nhóm collector chuyên biệt.

Heatmap dùng mẫu thô trước lần chạy đầu của tác vụ tạo dữ liệu theo giờ. SmartSolar AI cần worker tác vụ định kỳ của Odoo để xử lý hàng đợi Discuss.

## Cấu hình AI local 20B

Vào **Settings → Smart Solar AI** và bắt đầu với:

| Trường | Giá trị khuyến nghị |
|---|---|
| Provider | `Ollama` |
| Base URL | `http://localhost:11434` |
| Model | `gpt-oss:20b` hoặc model 20B có native tool calling |
| Temperature | `0.1` |
| Max output tokens | `1000` |
| Context window | `32768` |
| Max tool iterations | `5` |
| History limit | `6` |

Ví dụ chuẩn bị model mặc định với Ollama:

```bash
ollama pull gpt-oss:20b
ollama serve
```

Với database đã tồn tại, `ir.config_parameter` giữ giá trị model cũ khi nâng
module. Hãy kiểm tra lại trường **Model** sau khi upgrade.

## Quy tắc độ tin cậy của số liệu AI

- `list_metrics` công bố `supported`, `note`, loại metric và cách gộp mặc định.
- `available=false` hoặc `value=null` nghĩa là thiếu cảm biến/dữ liệu, không phải 0.
- `grid_dependency_pct` chưa khả dụng cho tới khi có công-tơ lấy lưới và tải riêng.
- Tổng kWh dùng counter qua `get_aggregate`; không cộng trực tiếp mẫu công suất W.
- Timeseries mặc định tối đa 240 điểm và trả `truncated/original_count` khi được lấy mẫu.
- Forecast, anomaly và health score không tạo số 0 thay thế khi lịch sử không đủ.
- Planner chỉ chấp nhận tool trả `ok=true`, retry một lần khi model bỏ qua hoặc gọi
  tool lỗi, đồng thời cache lời gọi trùng lặp trong cùng câu hỏi.

## Chạy test

```bash
odoo-bin -d <test_database> --test-enable --stop-after-init \
  -i smartsolar,smartsolar_environment,smartsolar_dashboard,smartsolar_ai,smartsolar_ai_chat,web_responsive \
  --test-tags /smartsolar,/smartsolar_environment,/smartsolar_dashboard,/smartsolar_ai,/smartsolar_ai_chat,/web_responsive
```

Chạy test giao diện với Node.js 22 và đường dẫn đến mã nguồn Odoo 19:

```bash
npm ci
ODOO_PROJECT_DIR=/path/to/odoo npm test
```

## Tài liệu

- [Kiến trúc toàn hệ thống](ARCHITECTURE.md)
- [AI Tool Layer](smartsolar_ai/README.md)
- [AI Chat trong Discuss](smartsolar_ai_chat/README.md)
- [Dashboard và cách đọc số liệu](smartsolar_dashboard/README.md)
- [Vận hành dịch vụ Odoo và bộ nhận MQSolar](ODOO_SERVICE.md)
- [Cài đặt và vận hành JK BMS](JK_BMS.md)
- [Audit dashboard](DASHBOARD_PERFORMANCE_AUDIT_20261014.md), [kiểm tra index](DB_INDEX_AUDIT_20261016.md) và [kiểm chứng sổ tích lũy](LIFETIME_KPI_VALIDATION_20261014.md) là các báo cáo theo ngày.

## License

Các module Smart Solar trong repo dùng giấy phép LGPL-3 theo manifest tương ứng.
