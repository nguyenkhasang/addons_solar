# SmartSolar Dashboard

## Tải dữ liệu và realtime

Tổng quan tải song song với thư viện Chart.js và có thể hiện trước biểu đồ.
Heatmap, lịch sử JK BMS và biểu đồ điện năng tải khi người xem đến gần vùng
hiển thị. Dashboard mở kênh realtime theo từng hệ thống được phép xem. Khung
dữ liệu realtime vẫn tiếp tục cập nhật khi người dùng xem biểu đồ lịch sử.

Mỗi thiết bị MPPT/inverter có ngưỡng mất dữ liệu 10 giây. Chấm trạng thái nháy
khi nhận khung mới. Di chuột vào đồng hồ của hàng thiết bị để xem lần nhận
gần nhất, lần lưu mẫu gần nhất và giờ đã tổng hợp đến. JK BMS có ngưỡng dữ liệu
cũ và mất kết nối riêng theo cấu hình pin.

## Khoảng thời gian và cách đọc số liệu

- Công suất tải nhà là công suất inverter cấp tải cộng công suất lấy lưới.
  Đồ thị công suất xếp chồng hai vùng này. PV và sạc/xả ước tính có đường riêng.
- Biểu đồ điện năng có bộ chọn riêng. **Hôm nay** và **Hôm qua** hiển thị từ
  00:00 đến 23:59:59 theo múi giờ vận hành, mỗi cột một giờ. Các giờ trong
  tương lai để trống. Thẻ **Tổng điện tiêu thụ** hiển thị điện
  inverter cấp tải cộng điện lấy lưới. Chỉ số tích lũy **Tổng điện cấp tải**
  đọc riêng điện inverter từ sổ tích lũy.
- Chi phí hỗ trợ biểu giá lũy tiến và giá cố định. Mặc định các bậc theo thứ tự
  là 0–100, trên 100–200, trên 200–400, trên 400–700 và trên 700 kWh, với giá
  1.901, 2.289, 2.894, 3.456 và 3.844 đ/kWh, VAT 8%. Các tham số có thể
  điều chỉnh trong cài đặt SmartSolar. Khối chi phí trong dashboard có thể thu gọn.

## Heatmap 30 ngày

Hiển thị công suất inverter cấp tải, PV hoặc tổng tải theo giờ. Giá trị từ
5 W bắt đầu có màu. Tác vụ `SmartSolar: tổng hợp dữ liệu bản đồ nhiệt` chạy
mỗi 10 phút để chuẩn bị các giờ đã hoàn tất. Truy vấn đọc lại mẫu thô ở mép
cửa sổ, giờ chưa tổng hợp và giờ bị đánh dấu khi mẫu đến muộn, sửa hoặc xóa.
Khi dọn raw theo chính sách giữ dữ liệu, heatmap còn có thể dùng summary giờ
hợp lệ. Khi chưa có bản tổng hợp, heatmap tự đọc dữ liệu thô.

Trong lần kiểm tra cục bộ tháng 12/2026 với 432.000 mẫu mô phỏng, thời gian
đọc trung vị khoảng 231 ms khi đọc thô và 10 ms khi dữ liệu theo giờ đã sẵn
sàng. Hai kết quả được đối chiếu bằng nhau. Đây là thời gian đọc backend
trong môi trường thử nghiệm.


## Battery estimate and BMS comparison

The estimated battery flow in System Overview uses controller output current.
Its estimate is `V_mppt_out * I_mppt_out - P_inverter_ac`.
No fixed MPPT efficiency or wattage offset is applied by this component.
PV input minus controller output is a difference between reported telemetry,
not a verified loss measurement. Inverter losses, sensor calibration and
measurement timing are not resolved by this estimate.

On 2026-10-07, 31 recent samples reported controller output/PV input between
90.9856% and 91.0113% (mean 90.9999%). This suggests the upstream current might
be derived using fixed efficiency; the upstream firmware has not been inspected.
At 08:21:52 Vietnam, PV=978.79815 W, V=55.110 V, I=16.161 A;
controller output=890.63271 W, nearby inverter AC=211 W, estimate=679.63271 W.
A separately reported BMS reading of 710 W needs matched timestamp and BMS
voltage/current before numerical calibration. Do not apply a constant +30 W
or an assumed efficiency to make one point match. Prefer direct BMS net power
for measured battery values. The existing JK BMS card shows the direct readings separately.


## Audit of battery widgets and charts

Live Status and System Overview share `SystemOverview.estimateBatteryFlow`.
PV input is displayed as PV, controller current as MPPT output current, and
battery power/current as signed estimates. Every incoming bus event updates
widgets, even when viewing a historical chart. Switching systems clears the
old live cache and updates the subscribed system channels. Missing or >10-second-skewed
battery counterparts remain null. Multi-device Live scopes require selecting
an appropriate supported scope; they are not silently reduced to one device.

Historical `battery_flow` is computed from retained raw rows, requiring a nearby
reading from every active configured charger and inverter in the system. V*I
is calculated before averaging. Controller powers are summed before subtracting
inverter AC once. Net current is returned only for a single MPPT/system scope.
Both signs are retained. `paired_count` vs `sample_count` describe which raw
observations were usable. Beyond raw retention the existing summaries cannot
recover this pairing or mean(V*I); net data and MPPT/PV output ratio stay unknown.
Existing PV/MPPT voltage/current history is retained with correct labels.

The MPPT/PV chart compares output V*I to PV input, not `charge_power/PV` (both of
which represented PV input). This is a telemetry ratio, not verified loss/BMS
measurement. No constant compensation or efficiency calibration is inserted.
Live chart buffers use a shared event timeline with nulls for missing samples.

Frontend checks are available through `npm test`. Use the Odoo test tag
`/smartsolar_dashboard` on a test database. See the [repo test setup](../README.md#chạy-test).


## Energy distribution quality

The distribution chart validates counter availability, stagnant readings versus
nonzero branch power, and counter/branch consistency when observed power covers
at least 80% of the window. If a branch counter is missing, stalled or inconsistent,
both branches use trapezoidal power-derived kWh on the same retained time segments
(maximum 300-second gap). Do not mix measured and estimated branches. Complete
retained day power metadata supports old ranges; partial edges use retained raw.
Coverage and the estimated source remain visible. Values retain six decimal places
to avoid erasing the small grid slice in short windows. Missing data is unavailable.

Live distribution uses distinct actual inverter timestamps in the Live buffer,
not the previously loaded historical distribution. Cached power does not create
observations during outages. The grid-dependency KPI uses the same validation
for the local-day-to-now window and exposes its estimate/coverage explicitly.
The upstream meaning of energy_total/limiter_total still requires verification;
the chart does not treat an inconsistent counter mapping as verified measurement.
