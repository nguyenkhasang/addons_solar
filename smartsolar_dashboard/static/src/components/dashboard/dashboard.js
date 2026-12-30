/** @odoo-module **/

import { Component, useState, useRef, onWillStart, onMounted, onPatched, onWillUnmount } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";
import { loadBundle } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { BmsHistory } from "../bms_history/bms_history";
import { SystemOverview } from "../system_overview/system_overview";

const TIME_RANGES = [
    { key: "realtime", label: "Trực tiếp" },
    { key: "1h", label: "1 giờ" },
    { key: "6h", label: "6 giờ" },
    { key: "12h", label: "12 giờ" },
    { key: "24h", label: "24 giờ" },
    { key: "1week", label: "1 Tuần" },
    { key: "1month", label: "1 Tháng" },
    { key: "3month", label: "3 Tháng" },
    { key: "6month", label: "6 Tháng" },
    { key: "1year", label: "1 Năm" },
    { key: "5year", label: "5 Năm" },
];

const ENERGY_RANGES = [
    { key: "realtime", label: "Trực tiếp", detail: "10 phút gần nhất · Mỗi cột 30 giây" },
    { key: "1h", label: "1 giờ", detail: "1 giờ gần nhất · Mỗi cột 5 phút" },
    { key: "6h", label: "6 giờ", detail: "6 giờ gần nhất · Mỗi cột 15 phút" },
    { key: "12h", label: "12 giờ", detail: "12 giờ gần nhất · Mỗi cột 30 phút" },
    { key: "day", label: "Hôm nay", detail: "Hôm nay · 00:00–23:59:59 · Mỗi cột 1 giờ" },
    { key: "yesterday", label: "Hôm qua", detail: "Hôm qua · 00:00–23:59:59 · Mỗi cột 1 giờ" },
    { key: "1week", label: "1 tuần", detail: "6 ngày trước và hôm nay · Mỗi cột 1 ngày" },
    { key: "1month", label: "1 tháng", detail: "Tháng hiện tại · Mỗi cột 1 ngày" },
    { key: "1year", label: "1 năm", detail: "12 tháng gồm tháng hiện tại · Mỗi cột 1 tháng" },
];

const HEATMAP_METRICS = [
    {
        key: "grid_out",
        label: "Inverter cấp tải",
        title: "Công suất inverter cấp tải",
        description: "Công suất AC trung bình inverter cấp vào hệ thống theo từng giờ",
    },
    {
        key: "pv_input",
        label: "Thu PV",
        title: "Công suất thu PV",
        description: "Công suất DC trung bình thu từ dàn PV theo từng giờ",
    },
    {
        key: "total_load",
        label: "Tổng tải",
        title: "Công suất tổng tải",
        description: "Tổng công suất tải trung bình (inverter cấp tải + lấy lưới) theo từng giờ",
    },
];

const COLORS = {
    primary: "#FFB800",
    accent: "#1E88E5",
    success: "#22C55E",
    danger: "#EF4444",
    warning: "#F59E0B",
    info: "#06B6D4",
    purple: "#8B5CF6",
    pink: "#EC4899",
    grid: "rgba(148, 163, 184, 0.18)",
};

const DEVICE_TIMEOUT_MS = 10_000;
const HEATMAP_REFRESH_MS = 5 * 60_000;
const REALTIME_RETRY_DELAYS_MS = [2_000, 5_000, 10_000];

export class SmartSolarDashboard extends Component {
    static template = "smartsolar.Dashboard";
    static props = ["*"];
    static components = { SystemOverview, BmsHistory };

    setup() {
        this.notification = useService("notification");
        this.action = useService("action");
        this.busService = useService("bus_service");

        this.state = useState({
            loading: true,
            chartsLoading: true,
            chartLibraryStatus: "loading",
            timeRange: "24h",
            energyRange: "1week",
            energyChartStatus: "",
            systemId: null,
            theme: localStorage.getItem("smartsolar_theme") || "light",
            viewMode: ["3d", "3d2"].includes(localStorage.getItem("smartsolar_view_mode"))
                ? localStorage.getItem("smartsolar_view_mode") : "2d",
            data: null,
            lastRefresh: null,
            lastLiveAt: null,
            chartsUpdatedAt: null,
            snapshotRefresh: null,
            autoRefresh: true,
            realtimeActive: false,
            heatmapMetric: "grid_out",
            heatmapTooltip: null,
            heatmapStatus: "idle",
        });

        this.timeRanges = TIME_RANGES;
        this.energyRanges = ENERGY_RANGES;
        this.heatmapMetrics = HEATMAP_METRICS;
        this.charts = {};
        this.refreshTimer = null;
        this._realtimeChannels = [];
        this._realtimeCallback = null;
        this._deviceRealtime = new Map();
        this._deviceHealthStartedAt = Date.now();
        this._overviewComponent = null;
        this._rt = useState({});
        // Buffer realtime chạy nền — luôn tích lũy dù không ở chế độ Live
        this._rtBuffer = {
            labels: [],
            gt_output: [], gt_limiter: [], gt_pv: [], gt_charge: [], gt_observed_at: [],
            cp_charge: [], cp_pv_v: [], cp_bat_v: [], cp_pv_input: [],
            bat_v: [], bat_v_min: [], bat_a: [], bat_net_a: [], bat_net_w: [],
            eff_pv_in: [], eff_charge: [], eff_pct: [],
            temp_map: {}, // { device_guid: { label, data[] } }
        };
        this._RT_MAX = 120;

        this.refs = {
            chargePower: useRef("chargePowerChart"),
            gridTie: useRef("gridTieChart"),
            energy: useRef("energyChart"),
            temperature: useRef("temperatureChart"),
            battery: useRef("batteryChart"),
            pvEfficiency: useRef("pvEfficiencyChart"),
            distribution: useRef("distributionChart"),
            heatmap: useRef("heatmapChart"),
        };

        onWillStart(async () => {
            this._chartLibraryPromise = loadBundle("web.chartjs_lib").then(() => true, () => false);
            await this._loadData();
        });

        onMounted(() => {
            if (this.state.data?.kpi) {
                this._loadCharts();
            } else {
                // A transient initial RPC failure should recover without a second page load.
                this._initialRetry = setTimeout(() => {
                    if (!this._disposed && !this.state.data?.kpi && !this.state.loading) this._refresh();
                }, 1000);
            }
            this._loadChartLibrary();
            this._startAutoRefresh();
            this._applyTheme();
            this._realtimeMounted = true;
            this._startRealtime();
            this._deviceHealthTimer = setInterval(() => this._refreshDeviceHealth(), 250);
            this._observeHeatmap();
            this._observeEnergyChart();
            this._heatmapTimer = setInterval(() => {
                if (this.state.autoRefresh) this._loadHeatmap();
            }, HEATMAP_REFRESH_MS);
        });
        onPatched(() => {
            this._observeHeatmap();
            this._observeEnergyChart();
        });

        onWillUnmount(() => {
            this._disposed = true;
            clearTimeout(this._initialRetry);
            this._stopAutoRefresh();
            clearInterval(this._energyChartTimer);
            clearInterval(this._deviceHealthTimer);
            clearInterval(this._heatmapTimer);
            this._heatmapObserver?.disconnect();
            this._heatmapResizeObserver?.disconnect();
            this._energyChartObserver?.disconnect();
            this._stopRealtime();
            this._destroyCharts();
        });
    }

    _onOverviewUpdate(component) {
        this._overviewComponent = component;
    }

    // ------------------------------------------------------------------
    // Data loading
    // ------------------------------------------------------------------
    async _loadChartLibrary() {
        const loaded = await this._chartLibraryPromise;
        if (this._disposed) return;
        this.state.chartLibraryStatus = loaded ? "ready" : "error";
        if (!loaded) return;
        if (this.state.timeRange === "realtime" && this._rtBuffer.labels.length) {
            this._renderRealtimeFromBuffer();
        } else if (!this.state.chartsLoading) {
            this._renderAllCharts();
        }
        if (this.energyChartData) this._renderEnergyChart();
    }

    async _loadData() {
        const generation = this._dataGeneration = (this._dataGeneration || 0) + 1;
        this.state.loading = true;
        try {
            const data = await rpc("/smartsolar/dashboard/overview", {
                system_id: this.state.systemId,
            });
            if (this._disposed || generation !== this._dataGeneration) return false;
            if (data && data.error) {
                this.notification.add(data.message || _t("Lỗi tải dữ liệu"), { type: "danger" });
                this.state.chartsLoading = false;
                return false;
            }
            // A dedicated energy response can arrive while overview is loading.
            // Do not replace newer cards with an older overview snapshot.
            const energy = this._energySnapshot;
            if (data?.kpi?.energy_widgets && data.cutoff) {
                if (energy?.systemId === this.state.systemId && energy.cutoff > data.cutoff) {
                    data.kpi.energy_widgets = energy.widgets;
                } else {
                    this._energySnapshot = {systemId: this.state.systemId,
                        cutoff: data.cutoff, widgets: data.kpi.energy_widgets};
                }
            }
            this.state.data = { ...this.state.data, ...data };
            // A raw snapshot can lag bus readings or a message received while
            // this RPC was in flight. Keep those newer device values visible.
            this._restoreDeviceRealtime();
            if (this._realtimeMounted) this._startRealtime();
            this.state.lastRefresh = new Date();
            this.state.snapshotRefresh = this.state.lastRefresh;
            return true;
        } catch (err) {
            if (this._disposed || generation !== this._dataGeneration) return false;
            this.state.chartsLoading = false;
            this.notification.add(_t("Không thể tải dữ liệu dashboard."), { type: "danger" });
            console.error(err);
            return false;
        } finally {
            if (!this._disposed && generation === this._dataGeneration) this.state.loading = false;
        }
    }

    async _loadCharts() {
        if (!this.state.data?.kpi || this._disposed) {
            this.state.chartsLoading = false;
            return;
        }
        const generation = this._dataGeneration;
        const range = this.state.timeRange;
        const systemId = this.state.systemId;
        const cutoff = this.state.data?.cutoff;
        if (range === "realtime" && this._rtBuffer.labels.length) {
            this.state.chartsLoading = false;
            this._renderRealtimeFromBuffer();
            return;
        }
        this.state.chartsLoading = true;
        try {
            const charts = await rpc("/smartsolar/dashboard/data", {
                time_range: range === "realtime" ? "2min" : range,
                system_id: systemId, end_at: cutoff,
                include_overview: false,
                include_energy_comparison: false,
                include_heatmap: false,
            });
            if (this._disposed || generation !== this._dataGeneration || range !== this.state.timeRange || systemId !== this.state.systemId) return;
            if (range === "realtime" && this._rtBuffer.labels.length) return;
            this.state.data = { ...this.state.data, ...charts };
            this.state.chartsUpdatedAt = new Date();
            this._renderAllCharts();
        } catch (err) {
            if (!this._disposed && generation === this._dataGeneration) this.notification.add(_t("Không thể tải biểu đồ dashboard."), {type: "warning"});
        } finally {
            if (!this._disposed && generation === this._dataGeneration) this.state.chartsLoading = false;
        }
    }

    async _refresh() {
        if (await this._loadData() !== false) await this._loadCharts();
    }

    _observeEnergyChart() {
        const canvas = this.refs.energy?.el;
        if (this._energyChartActivated || !canvas || canvas === this._energyChartCanvas) return;
        this._energyChartCanvas = canvas;
        this._energyChartObserver?.disconnect();
        this._energyChartObserver = new IntersectionObserver(([entry]) => {
            if (!entry.isIntersecting || this._disposed || canvas !== this._energyChartCanvas
                || this._energyChartActivated) return;
            this._energyChartActivated = true;
            this._energyChartObserver.disconnect();
            this._loadEnergyChart();
            this._startEnergyChartRefresh();
        }, { rootMargin: "240px 0px" });
        this._energyChartObserver.observe(canvas);
    }

    async _loadEnergyChart() {
        const range = this.state.energyRange;
        const systemId = this.state.systemId;
        if (this._disposed || !this._energyChartActivated || this._energyChartRequest) return;
        const token = {};
        this._energyChartRequest = token;
        if (!this.energyChartData) this.state.energyChartStatus = "Đang tải điện năng…";
        try {
            const data = await rpc("/smartsolar/dashboard/energy_chart", {
                time_range: range, system_id: systemId,
            });
            if (this._disposed || this._energyChartRequest !== token) return;
            this.energyChartData = data;
            this._renderEnergyChart();
            this.state.energyChartStatus = "";
        } catch {
            if (!this._disposed && this._energyChartRequest === token) {
                this.state.energyChartStatus = "Không thể cập nhật biểu đồ điện năng.";
            }
        } finally {
            if (this._energyChartRequest === token) this._energyChartRequest = null;
        }
    }

    _startEnergyChartRefresh() {
        clearInterval(this._energyChartTimer);
        const seconds = this.state.energyRange === "realtime"
            ? 15 : (this.state.data?.kpi?.refresh_interval ?? 60);
        if (this._energyChartActivated && this.state.autoRefresh && seconds > 0) {
            this._energyChartTimer = setInterval(() => this._loadEnergyChart(), seconds * 1000);
        }
    }

    _resetEnergyChart() {
        this._energyChartRequest = null;
        this.energyChartData = null;
        this._clearEnergyChart();
    }

    onEnergyRangeChange(range) {
        if (range === this.state.energyRange) return;
        this._energyChartActivated = true;
        this._energyChartObserver?.disconnect();
        this.state.energyRange = range;
        this._resetEnergyChart();
        this._loadEnergyChart();
        this._startEnergyChartRefresh();
    }

    get energyRangeDetail() {
        return this.energyRanges.find(item => item.key === this.state.energyRange)?.detail;
    }

    // ------------------------------------------------------------------
    // Auto refresh
    // ------------------------------------------------------------------
    _startAutoRefresh() {
        this._stopAutoRefresh();
        if (this.state.timeRange === "realtime") return;
        const interval = (this.state.data?.kpi?.refresh_interval || 60) * 1000;
        if (!this.state.autoRefresh || interval <= 0) return;
        this.refreshTimer = setInterval(() => this._refresh(), interval);
    }

    _stopAutoRefresh() {
        if (this.refreshTimer) {
            clearInterval(this.refreshTimer);
            this.refreshTimer = null;
        }
    }

    toggleAutoRefresh() {
        this.state.autoRefresh = !this.state.autoRefresh;
        this._startEnergyChartRefresh();
        if (this.state.autoRefresh) {
            this._startAutoRefresh();
        } else {
            this._stopAutoRefresh();
        }
    }

    // ------------------------------------------------------------------
    // Theme
    // ------------------------------------------------------------------
    setViewMode(mode) {
        this.state.viewMode = mode;
        localStorage.setItem("smartsolar_view_mode", mode);
    }

    get is3dView() {
        return this.state.viewMode === "3d" || this.state.viewMode === "3d2";
    }

    toggleTheme() {
        this.state.theme = this.state.theme === "light" ? "dark" : "light";
        localStorage.setItem("smartsolar_theme", this.state.theme);
        this._applyTheme();
        this._renderAllCharts();
        this._renderHeatmapChart();
        if (this.energyChartData) this._renderEnergyChart();
    }

    _applyTheme() {
        const root = document.querySelector(".o_smartsolar_dashboard");
        if (root) {
            root.classList.toggle("dark", this.state.theme === "dark");
        }
    }

    // ------------------------------------------------------------------
    // Filters
    // ------------------------------------------------------------------
    async onTimeRangeChange(key) {
        if (this.state.timeRange === key) return;
        this.state.timeRange = key;
        if (key === "realtime") {
            this._stopAutoRefresh();
            await this._loadCharts();
        } else {
            await this._refresh();
            this._startAutoRefresh();
        }
    }

    async onSystemChange(ev) {
        const val = ev.target.value;
        this.state.systemId = val ? parseInt(val, 10) : null;
        this._heatmapRequest = null;
        this._heatmapData = null;
        this._heatmapLoadedAt = null;
        this._heatmapLayout = null;
        this.state.heatmapTooltip = null;
        this.state.heatmapStatus = "idle";
        this._renderHeatmapChart();
        this._loadHeatmap();
        this._resetEnergyChart();
        this._stopRealtime();
        this._deviceRealtime?.clear();
        this.state.lastLiveAt = null;
        this._deviceHealthStartedAt = Date.now();
        for (const key of Object.keys(this._rt)) delete this._rt[key];
        for (const value of Object.values(this._rtBuffer)) {
            if (Array.isArray(value)) value.length = 0;
        }
        this._rtBuffer.temp_map = {};
        if (this._overviewComponent) {
            for (const [key, value] of Object.entries(this._overviewComponent.state)) {
                this._overviewComponent.state[key] = typeof value === 'boolean' ? false : (typeof value === 'string' ? '' : null);
            }
            this._overviewComponent._updateBatteryFlow();
        }
        await Promise.all([this._refresh(), this._loadEnergyChart()]);
        this._startEnergyChartRefresh();
        await this._startRealtime();
    }

    onManualRefresh() {
        this._loadEnergyChart();
        this._loadHeatmap(true);
        if (this.state.timeRange === "realtime" && this.state.data?.kpi) {
            this._startRealtime();
            return this._loadCharts();
        }
        this._refresh();
    }

    _observeHeatmap() {
        const canvas = this.refs.heatmap?.el;
        if (canvas === this._heatmapCanvas) return;
        this._heatmapCanvas = canvas;
        this._heatmapVisible = false;
        this._heatmapObserver?.disconnect();
        this._heatmapResizeObserver?.disconnect();
        if (!canvas) return;
        this._heatmapObserver = new IntersectionObserver(([entry]) => {
            if (this._disposed || canvas !== this._heatmapCanvas) return;
            this._heatmapVisible = entry.isIntersecting;
            if (this.state.autoRefresh || this.state.heatmapStatus === "idle") this._loadHeatmap();
        });
        this._heatmapObserver.observe(canvas.parentElement);
        this._heatmapResizeObserver = new ResizeObserver(() => this._renderHeatmapChart());
        this._heatmapResizeObserver.observe(canvas.parentElement);
    }

    async _loadHeatmap(force = false) {
        if (this._disposed || !this._heatmapVisible || this._heatmapRequest) return;
        if (!force && this._heatmapLoadedAt != null && Date.now() - this._heatmapLoadedAt < HEATMAP_REFRESH_MS) return;
        const token = {};
        this._heatmapRequest = token;
        if (!this._heatmapData) this.state.heatmapStatus = "loading";
        try {
            const data = await rpc("/smartsolar/dashboard/heatmap", {system_id: this.state.systemId});
            if (this._disposed || this._heatmapRequest !== token) return;
            this._heatmapData = data;
            this._heatmapLoadedAt = Date.now();
            this.state.heatmapStatus = "ready";
            this._renderHeatmapChart();
        } catch {
            if (!this._disposed && this._heatmapRequest === token) this.state.heatmapStatus = "error";
        } finally {
            if (this._heatmapRequest === token) this._heatmapRequest = null;
        }
    }

    onRetryHeatmap() { this._loadHeatmap(true); }

    onHeatmapMetricChange(key) {
        if (this.state.heatmapMetric === key) return;
        this.state.heatmapMetric = key;
        this.state.heatmapTooltip = null;
        this._renderHeatmapChart();
    }

    onHeatmapMouseMove(ev) {
        const layout = this._heatmapLayout;
        if (!layout) return;

        const rect = ev.currentTarget.getBoundingClientRect();
        const x = (ev.clientX - rect.left) * (layout.cssW / rect.width);
        const y = (ev.clientY - rect.top) * (layout.cssH / rect.height);
        const hourIndex = Math.floor((x - layout.labelW) / layout.cellW);
        const dayIndex = Math.floor((y - layout.paddingTop) / layout.cellH);
        const isOutside = x < layout.labelW
            || hourIndex < 0 || hourIndex >= layout.hours.length
            || y < layout.paddingTop
            || dayIndex < 0 || dayIndex >= layout.days.length;

        if (isOutside) {
            this.state.heatmapTooltip = null;
            return;
        }

        const current = this.state.heatmapTooltip;
        if (current?.dayIndex === dayIndex && current?.hourIndex === hourIndex) return;

        const hour = layout.hours[hourIndex];
        this.state.heatmapTooltip = {
            dayIndex,
            hourIndex,
            day: layout.days[dayIndex],
            time: `${String(hour).padStart(2, "0")}:00–${String(hour + 1).padStart(2, "0")}:00`,
            value: (layout.values[dayIndex] || [])[hourIndex] || 0,
            left: Math.min(Math.max(layout.labelW + (hourIndex + 0.5) * layout.cellW, 90), layout.cssW - 90),
            top: Math.max(layout.paddingTop + dayIndex * layout.cellH, 64),
        };
    }

    onHeatmapMouseLeave() {
        this.state.heatmapTooltip = null;
    }

    // ------------------------------------------------------------------
    // Realtime (bus subscription — always active)
    // ------------------------------------------------------------------
    async _startRealtime(attempt = 0) {
        const systems = this.state.systemId ? [{ id: this.state.systemId }] : (this.state.data?.systems || []);
        const channels = systems.map(system => `smartsolar.realtime.${system.id}`);
        if (this._disposed || channels.join() === this._realtimeChannels?.join()) return;
        if (this._realtimeChannels?.length) this._stopRealtime();
        this._clearRealtimeRetry();
        this._realtimeChannels = channels;
        if (!channels.length) return;
        const inScope = (payload) => this._realtimeChannels === channels
            && channels.includes(`smartsolar.realtime.${payload.system_id}`);
        const confirmReception = () => {
            if (this.state.realtimeActive) return;
            this.state.realtimeActive = true;
            this._clearRealtimeRetry();
        };
        this._realtimeCallback = (payload) => {
            if (!inScope(payload) || !["charge_power", "grid_tie_inverter"].includes(payload.device_type)) return;
            this._appendRealtimePoint(payload);
            confirmReception();
            this._queueEnergyWidgets();
            this.state.lastRefresh = new Date();
        };
        this.busService.subscribe("smartsolar_data", this._realtimeCallback);
        this._bmsCallback = (payload) => {
            if (!this.state.data || !inScope(payload)) return;
            this._updateBmsFromRealtime(payload);
            confirmReception();
        };
        this.busService.subscribe("smartsolar_bms", this._bmsCallback);
        const resendWhileSilent = (index) => {
            const delay = REALTIME_RETRY_DELAYS_MS[index];
            if (this.state.realtimeActive || delay === undefined) return;
            this._realtimeRetryTimer = setTimeout(() => {
                this._realtimeRetryTimer = null;
                if (this._disposed || this._realtimeChannels !== channels || this.state.realtimeActive) return;
                // Ask the worker to send its channels again without registering duplicate channels.
                this.busService.forceUpdateChannels();
                resendWhileSilent(index + 1);
            }, delay);
        };
        resendWhileSilent(attempt);
        const registrations = await Promise.allSettled(channels.map(channel => this.busService.addChannel(channel)));
        if (this._disposed || this._realtimeChannels !== channels) {
            for (const channel of channels) {
                if (!this._realtimeChannels.includes(channel)) this.busService.deleteChannel(channel);
            }
            return;
        }
        if (registrations.some(result => result.status === "rejected")) {
            this._stopRealtime();
            const delay = REALTIME_RETRY_DELAYS_MS[attempt];
            if (delay !== undefined) {
                this._realtimeRetryTimer = setTimeout(() => this._startRealtime(attempt + 1), delay);
            }
        }
    }

    _clearRealtimeRetry() {
        if (this._realtimeRetryTimer != null) clearTimeout(this._realtimeRetryTimer);
        this._realtimeRetryTimer = null;
    }

    _stopRealtime() {
        this._clearRealtimeRetry();
        if (this._energyTimer != null) clearTimeout(this._energyTimer);
        this._energyTimer = null;
        this._energyDirty = false;
        this._energyRequest = null;
        this._energyLastRequestAt = undefined;
        this._energySnapshot = null;
        if (this._bmsCallback) {
            this.busService.unsubscribe("smartsolar_bms", this._bmsCallback);
            this._bmsCallback = null;
        }
        this.state.realtimeActive = false;
        if (this._realtimeCallback) {
            this.busService.unsubscribe("smartsolar_data", this._realtimeCallback);
            this._realtimeCallback = null;
        }
        for (const channel of this._realtimeChannels || []) this.busService.deleteChannel(channel);
        this._realtimeChannels = [];
    }

    _queueEnergyWidgets() {
        if (this._disposed || !this.state.data?.kpi) return;
        this._energyDirty = true;
        if (this._energyTimer != null || this._energyRequest) return;
        // Throttle, not debounce: a continuous stream must still update cards.
        const delay = Math.max(0, (this._energyLastRequestAt ?? Date.now()) + 5000 - Date.now());
        this._energyTimer = setTimeout(() => {
            this._energyTimer = null;
            this._loadEnergyWidgets();
        }, delay);
    }

    async _loadEnergyWidgets() {
        if (this._disposed || !this._energyDirty || this._energyRequest) return;
        this._energyDirty = false;
        const token = {systemId: this.state.systemId, generation: this._dataGeneration};
        this._energyRequest = token;
        this._energyLastRequestAt = Date.now();
        try {
            const data = await rpc("/smartsolar/dashboard/energy_widgets", {system_id: token.systemId});
            if (this._disposed || this._energyRequest !== token || token.systemId !== this.state.systemId
                || token.generation !== this._dataGeneration || !this.state.data?.kpi
                || !data?.energy_widgets || !data.cutoff) return;
            if (this._energySnapshot?.systemId === token.systemId && this._energySnapshot.cutoff > data.cutoff) return;
            this._energySnapshot = {systemId: token.systemId, cutoff: data.cutoff, widgets: data.energy_widgets};
            this.state.data.kpi.energy_widgets = data.energy_widgets;
        } catch {
            // Keep the last confirmed values. A later bus event retries; no
            // polling loop or extrapolated kWh while the connection is down.
        } finally {
            if (this._energyRequest === token) {
                this._energyRequest = null;
                if (this._energyDirty) this._queueEnergyWidgets();
            }
        }
    }

    _restoreDeviceRealtime() {
        for (const msg of this._deviceRealtime?.values() || []) {
            this._updateDeviceFromRealtime(msg, true);
        }
        this._refreshDeviceHealth();
    }

    _updateDeviceFromRealtime(msg, snapshot = false) {
        const data = this.state.data;
        if (!data?.devices || (this.state.systemId && Number(msg.system_id) !== Number(this.state.systemId))) return;
        const matches = data.devices.filter(dev =>
            (msg.device_id != null ? Number(dev.id) === Number(msg.device_id) : dev.guid && dev.guid === msg.device_guid)
            && (!dev.system_id || Number(dev.system_id) === Number(msg.system_id))
            && dev.type === msg.device_type);
        if (matches.length !== 1) return;
        const dev = matches[0];
        this._deviceRealtime ||= new Map();
        const previous = this._deviceRealtime.get(dev.id);
        if (msg.label && previous?.label && msg.label < previous.label) return;
        if (snapshot && msg.label && dev.last_sync && msg.label <= dev.last_sync) return;
        const power = dev.type === 'charge_power' ? (msg.pv_input_power ?? msg.charge_power) : msg.output_power;
        const valid = value => typeof value === 'number' && Number.isFinite(value);
        const persisted = msg.persisted_at && (!dev.last_persisted || msg.persisted_at > dev.last_persisted);
        const next = { ...dev, is_online: true, offline_minutes: null,
            power: valid(power) ? power : dev.power,
            temperature: valid(msg.temperature) ? msg.temperature : dev.temperature,
            last_sync: msg.label || dev.last_sync,
            last_received: msg.label || dev.last_received,
            last_persisted: persisted ? msg.persisted_at : dev.last_persisted };
        next.status = next.temperature >= (data.kpi?.temperature_alert ?? 60) ? 'warning' : 'online';
        data.devices = data.devices.map(item => item.id === dev.id ? next : item);
        if (!snapshot) {
            const receivedAt = Date.now();
            this._deviceRealtime.set(dev.id, {
                ...previous, ...msg, receivedAt,
                pulse: previous?.pulse === "a" ? "b" : "a",
            });
            this.state.lastLiveAt = receivedAt;
            this._refreshDeviceHealth(receivedAt);
        }
        return true;
    }

    _refreshDeviceHealth(now = Date.now()) {
        const data = this.state.data;
        if (!data?.devices || !data.kpi) return;
        if (data.bms?.length) this._refreshBmsConnection(now);
        let changed = false;
        let online = 0;
        let offline = 0;
        const devices = data.devices.map(dev => {
            // Server snapshot labels are UTC+7. Live frames can be newer than
            // the most recently persisted sample for this device.
            const syncedAt = dev.last_sync ? Date.parse(dev.last_sync.replace(" ", "T") + "+07:00") : NaN;
            const receivedAt = this._deviceRealtime?.get(dev.id)?.receivedAt;
            const lastSeen = receivedAt ?? (syncedAt || 0);
            const age = lastSeen ? now - lastSeen : Infinity;
            const waiting = this._deviceHealthStartedAt != null && receivedAt == null && !dev.last_received;
            if (!waiting && (receivedAt != null || dev.is_online) && age <= DEVICE_TIMEOUT_MS) {
                online++;
                if (dev.is_online) return dev;
                changed = true;
                return { ...dev, is_online: true, offline_minutes: null,
                    status: dev.temperature >= (data.kpi.temperature_alert ?? 60) ? "warning" : "online" };
            }
            if (waiting && now - this._deviceHealthStartedAt <= DEVICE_TIMEOUT_MS) {
                if (dev.status === "waiting") return dev;
                changed = true;
                return { ...dev, is_online: false, status: "waiting", offline_minutes: null };
            }
            offline++;
            const minutes = lastSeen ? Math.max(0, Math.floor(age / 60_000)) : null;
            if (!dev.is_online && dev.status === "offline" && dev.offline_minutes === minutes) return dev;
            changed = true;
            return { ...dev, is_online: false, status: "offline", offline_minutes: minutes };
        });
        if (changed) data.devices = devices;
        if (data.kpi.total_devices !== devices.length) data.kpi.total_devices = devices.length;
        if (data.kpi.online_devices !== online) data.kpi.online_devices = online;
        if (data.kpi.offline_devices !== offline) data.kpi.offline_devices = offline;
    }

    _updateBmsFromRealtime(payload) {
        const existing = this.state.data.bms || [];
        const previous = existing.find(battery => battery.id === payload.id);
        const seen = Date.parse(payload.last_seen || payload.timestamp);
        const previousSeen = Date.parse(previous?.last_seen || previous?.timestamp);
        if (seen < previousSeen || (previous?.busPulse && seen === previousSeen)) return;
        const battery = { ...payload, busPulse: previous?.busPulse === "a" ? "b" : "a" };
        this.state.data.bms = [...existing.filter(item => item.id !== battery.id), battery]
            .sort((a, b) => a.id - b.id);
    }

    _refreshBmsConnection(now) {
        const batteries = this.state.data.bms;
        const updated = batteries.map(battery => {
            const seen = Date.parse(battery.last_seen || battery.timestamp);
            if (!Number.isFinite(seen)) return battery;
            const age = Math.max(0, (now - seen) / 1000);
            let status = "online";
            if (age > battery.offline_seconds) status = "offline";
            else if (age >= battery.stale_seconds) status = "stale";
            return status === battery.status ? battery : { ...battery, status };
        });
        if (updated.some((battery, index) => battery !== batteries[index])) {
            this.state.data.bms = updated;
        }
    }

    bmsSyncLabel(value) {
        const seen = Date.parse(value);
        if (!Number.isFinite(seen)) return "—";
        return new Date(seen).toLocaleTimeString("vi-VN", {
            timeZone: "Asia/Ho_Chi_Minh", hour: "2-digit", minute: "2-digit", second: "2-digit",
        });
    }

    bmsConnectionLabel(status) {
        return { online: "Đang kết nối", stale: "Dữ liệu cũ", offline: "Mất kết nối" }[status] || "Đang chờ dữ liệu";
    }

    bmsDotClass(battery) {
        return battery.status === "online" && battery.busPulse ? `online pulse-${battery.busPulse}` : battery.status;
    }

    deviceDotClass(dev) {
        const pulse = this._deviceRealtime?.get(dev.id)?.pulse;
        return pulse && dev.is_online ? `${dev.status} pulse-${pulse}` : dev.status;
    }

    deviceSyncLabel(value) {
        return value ? (value.length >= 19 ? value.slice(11, 19) : value) : '—';
    }

    deviceSyncDetails(dev) {
        return [
            _t("Nhận gần nhất") + " · " + (dev.last_received || "—"),
            _t("Lưu mẫu gần nhất") + " · " + (dev.last_persisted || "—"),
            _t("Tổng hợp đến") + " · " + (dev.last_summarized || "—"),
        ].join("\n");
    }

    _appendRealtimePoint(msg) {
        const acceptedDevice = this._updateDeviceFromRealtime(msg);
        const MAX = this._RT_MAX;
        const label = msg.label || "";
        const buf = this._rtBuffer;
        const firstLiveFrame = buf.labels.length === 0;

        const _push = (arr, val) => { arr.push(val); if (arr.length > MAX) arr.shift(); };

        if (msg.device_type === "grid_tie_inverter") {
            this._rt.grid_out_w = msg.output_power ?? 0;
            this._rt.grid_in_w = msg.limiter_power ?? 0;
            this._rt.inverter_seen = true;
            this._rt.inverter_at = msg.label || "";
            this._rt.inverter_system = msg.system_id;
        }
        if (msg.device_type === "charge_power") {
            this._rt.pv_w = msg.pv_input_power ?? msg.charge_power ?? 0;
            this._rt.bat_v = msg.bat_voltage ?? null;
            this._rt.bat_a = msg.bat_current ?? null;
            this._rt.pv_v = msg.pv_voltage ?? null;
            this._rt.charger_seen = true;
            this._rt.charger_at = msg.label || "";
            this._rt.charger_system = msg.system_id;
        }
        const flow = this.realtimeBatteryFlow;
        this._rt.charge_w = flow.net;
        this._rt.mppt_w = flow.gross;
        this._rt.net_a = flow.current;
        const ratio = this._rt.pv_w > 0 && flow.gross !== null
            ? flow.gross / this._rt.pv_w * 100 : null;
        // Every buffer series shares one label per bus event. Missing values
        // stay null so a chart never converts missing data into charge or zero.
        _push(buf.labels, label);
        for (const [key, value] of Object.entries({
            gt_output: this._rt.grid_out_w ?? null, gt_limiter: this._rt.grid_in_w ?? null,
            gt_observed_at: this._rt.inverter_at || null,
            gt_pv: this._rt.pv_w ?? null, gt_charge: flow.net,
            cp_charge: this._rt.pv_w ?? null, cp_pv_v: this._rt.pv_v ?? null,
            cp_bat_v: this._rt.bat_v ?? null, cp_pv_input: this._rt.pv_w ?? null,
            bat_v: this._rt.bat_v ?? null, bat_v_min: this._rt.bat_v ?? null,
            bat_a: this._rt.bat_a ?? null, bat_net_a: flow.current, bat_net_w: flow.net,
            eff_pv_in: this._rt.pv_w ?? null, eff_charge: flow.gross, eff_pct: ratio,
        })) _push(buf[key], value);
        // Temperature buffer theo device
        const guid = msg.device_guid || "unknown";
        const newDeviceSeries = !buf.temp_map[guid];
        if (newDeviceSeries) buf.temp_map[guid] = {label: guid, data: Array(Math.max(0, buf.labels.length-1)).fill(null)};
        for (const [device, series] of Object.entries(buf.temp_map)) {
            _push(series.data, device === guid ? (msg.temperature ?? null) : null);
        }

        // Nếu đang ở chế độ Live → cập nhật chart trực tiếp
        if (this.state.timeRange === "realtime") {
            if (firstLiveFrame || newDeviceSeries) {
                this.state.chartsLoading = false;
                this._renderRealtimeFromBuffer();
            } else {
                this._appendToCharts(msg, label);
            }
            this.state.lastRefresh = new Date();
        }

        // Cập nhật SystemOverview luôn
        if (this._overviewComponent && acceptedDevice) {
            this._overviewComponent.updateFromRealtime(msg);
        }
    }

    _appendToCharts(msg, label) {
        const MAX = this._RT_MAX;
        const _addLabel = (chart) => {
            if (!chart) return;
            chart.data.labels.push(this._fmtLabel(label));
            if (chart.data.labels.length > MAX) chart.data.labels.shift();
        };
        const _addDataset = (chart, idx, val) => {
            if (!chart?.data?.datasets?.[idx]) return;
            chart.data.datasets[idx].data.push(val);
            if (chart.data.datasets[idx].data.length > MAX) chart.data.datasets[idx].data.shift();
        };

        if (msg.device_type === "grid_tie_inverter" || msg.device_type === "charge_power") {
            const flow = this.realtimeBatteryFlow;
            const values = {
                gridTie: [this._rt.grid_out_w ?? null, this._rt.grid_in_w ?? null, this._rt.pv_w ?? null, flow.net],
                chargePower: [this._rt.pv_w ?? null, this._rt.pv_v ?? null],
                battery: [this._rt.bat_v ?? null, flow.current],
                pvEfficiency: [this._rt.pv_w ?? null, flow.gross,
                    this._rt.pv_w > 0 && flow.gross !== null ? flow.gross / this._rt.pv_w * 100 : null],
            };
            for (const [name, points] of Object.entries(values)) {
                const chart = this.charts[name];
                _addLabel(chart);
                points.forEach((value, index) => _addDataset(chart, index, value));
                chart?.update("quiet");
            }
            this._renderDistributionChart();
        }
        if (this.charts.temperature) {
            const tChart = this.charts.temperature;
            tChart.data.labels.push(this._fmtLabel(label));
            if (tChart.data.labels.length > MAX) tChart.data.labels.shift();
            const device = this.state.data?.devices?.find(d => d.guid === msg.device_guid);
            for (const ds of tChart.data.datasets) {
                ds.data.push(ds.label === msg.device_guid || ds.label === device?.name ? (msg.temperature ?? null) : null);
                if (ds.data.length > MAX) ds.data.shift();
            }
            tChart.update("quiet");
        }
    }

    // ------------------------------------------------------------------
    // Chart rendering
    // ------------------------------------------------------------------
    _destroyCharts(keepEnergy = false) {
        for (const [key, chart] of Object.entries(this.charts)) {
            if (keepEnergy && key === "energy") continue;
            chart?.destroy();
            delete this.charts[key];
        }
    }

    _renderAllCharts() {
        if (!this.state.data || typeof Chart === "undefined") return;
        this._destroyCharts(true);
        this._renderChargePowerChart();
        this._renderGridTieChart();
        this._renderTemperatureChart();
        this._renderBatteryChart();
        this._renderPvEfficiencyChart();
        this._renderDistributionChart();
    }

    _renderRealtimeFromBuffer() {
        if (!this.state.data || typeof Chart === "undefined") return;
        const buf = this._rtBuffer;
        this._destroyCharts(true);

        // Keep chart arrays separate: both the buffer and Chart.js receive later frames.
        const saved = this.state.data;
        this.state.data = {
            ...saved,
            charge_power: {
                ...saved.charge_power,
                labels: buf.labels,
                avg_power: [...buf.cp_charge],
                pv_voltage: [...buf.cp_pv_v],
                bat_voltage: [...buf.cp_bat_v],
                pv_input_power: [...buf.cp_pv_input],
            },
            grid_tie: {
                ...saved.grid_tie,
                labels: buf.labels,
                output_power: [...buf.gt_output],
                limiter_power: [...buf.gt_limiter],
            },
            battery: {
                ...saved.battery,
                labels: buf.labels,
                bat_voltage: [...buf.bat_v],
                bat_voltage_min: [...buf.bat_v_min],
                bat_current: [...buf.bat_a],
            },
            battery_flow: {labels: buf.labels, net_power: [...buf.bat_net_w], net_current: [...buf.bat_net_a]},
            pv_efficiency: {
                ...saved.pv_efficiency,
                labels: buf.labels,
                pv_input_power: [...buf.eff_pv_in],
                charge_power: [...buf.eff_charge],
                efficiency: [...buf.eff_pct],
            },
            temperature: {
                labels: buf.labels,
                series: Object.values(buf.temp_map).map(series => ({...series, data: [...series.data]})),
                source: 'realtime',
            },
        };

        this._renderChargePowerChart();
        this._renderGridTieChart();
        this._renderTemperatureChart();
        this._renderBatteryChart();
        this._renderPvEfficiencyChart();
        this._renderDistributionChart();

        this.state.data = saved;
    }

    _commonChartOptions(extra = {}) {
        const isDark = this.state.theme === "dark";
        const tickColor = isDark ? "#cbd5e1" : "#475569";
        const isRealtime = this.state.timeRange === "realtime";
        return {
            responsive: true,
            maintainAspectRatio: false,
            animation: isRealtime ? false : { duration: 300 },
            interaction: { mode: "index", intersect: false },
            plugins: {
                legend: {
                    position: "top",
                    labels: { color: tickColor, usePointStyle: true, padding: 14, font: { size: 12 } },
                },
                tooltip: {
                    backgroundColor: isDark ? "#1e293b" : "#0f172a",
                    titleColor: "#fff",
                    bodyColor: "#fff",
                    padding: 10,
                    cornerRadius: 8,
                    displayColors: true,
                },
            },
            scales: {
                x: {
                    ticks: { color: tickColor, maxRotation: 0, autoSkip: true, maxTicksLimit: 10 },
                    grid: { color: COLORS.grid },
                },
                y: {
                    ticks: { color: tickColor },
                    grid: { color: COLORS.grid },
                },
            },
            ...extra,
        };
    }

    _renderChargePowerChart() {
        const canvas = this.refs.chargePower.el;
        if (!canvas) return;
        const cp = this.state.data.charge_power;
        if (!cp || !cp.labels.length) { this._showEmpty(canvas); return; }
        const ctx = canvas.getContext("2d");
        const gradient = ctx.createLinearGradient(0, 0, 0, 280);
        gradient.addColorStop(0, "rgba(255, 184, 0, 0.45)");
        gradient.addColorStop(1, "rgba(255, 184, 0, 0.02)");
        this.charts.chargePower = new Chart(ctx, {
            type: "line",
            data: {
                labels: cp.labels.map(this._fmtLabel.bind(this)),
                datasets: [
                    { label: "Công suất PV vào (W)", data: cp.avg_power, borderColor: COLORS.primary, backgroundColor: gradient, borderWidth: 2, fill: true, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y" },
                    { label: "Điện áp PV (V)", data: cp.pv_voltage, borderColor: COLORS.accent, borderWidth: 1.6, borderDash: [4, 4], fill: false, tension: 0.3, pointRadius: 0, yAxisID: "y1" },
                ],
            },
            options: this._commonChartOptions({
                scales: {
                    x: this._commonChartOptions().scales.x,
                    y: { ...this._commonChartOptions().scales.y, position: "left", title: { display: true, text: "Công suất (W)", color: this.state.theme === "dark" ? "#cbd5e1" : "#475569" } },
                    y1: { position: "right", ticks: { color: this.state.theme === "dark" ? "#cbd5e1" : "#475569" }, grid: { drawOnChartArea: false }, title: { display: true, text: "Điện áp (V)", color: this.state.theme === "dark" ? "#cbd5e1" : "#475569" } },
                },
            }),
        });
    }

    _renderGridTieChart() {
        const canvas = this.refs.gridTie.el;
        if (!canvas) return;
        const gt = this.state.data.grid_tie;
        if (!gt || !gt.labels.length) { this._showEmpty(canvas); return; }
        const ctx = canvas.getContext("2d");
        const gradient = ctx.createLinearGradient(0, 0, 0, 280);
        gradient.addColorStop(0, "rgba(30, 136, 229, 0.40)");
        gradient.addColorStop(1, "rgba(30, 136, 229, 0.02)");
        const cp = this.state.data.charge_power;
        const options = this._commonChartOptions();
        options.scales.x.stacked = true;
        options.scales.y.stacked = true;
        options.scales.y.title = { display: true, text: "Công suất (W)", color: options.scales.y.ticks.color };
        options.plugins.legend.labels.sort = (a, b) => a.datasetIndex - b.datasetIndex;
        options.plugins.tooltip.callbacks = {
            footer: items => {
                const point = items[0];
                if (!point) return "";
                // Read chart data so the total also follows appended Live samples.
                const datasets = point.chart.data.datasets;
                const inverter = datasets[0].data[point.dataIndex];
                const grid = datasets[1].data[point.dataIndex];
                if (inverter == null || grid == null) return "Tổng tải: chưa đủ dữ liệu";
                return `Tổng tải: ${this.fmtNumber(inverter + grid, 0)} W`;
            },
        };
        this.charts.gridTie = new Chart(ctx, {
            type: "line",
            data: {
                labels: gt.labels.map(this._fmtLabel.bind(this)),
                datasets: [
                    {
                        label: "Inverter cấp tải (W)", data: gt.output_power,
                        borderColor: COLORS.accent, backgroundColor: gradient, borderWidth: 2,
                        fill: "origin", stack: "house_load", order: 1, spanGaps: false,
                        tension: 0.35, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y",
                    },
                    {
                        label: "Lấy lưới (W)", data: gt.limiter_power,
                        borderColor: COLORS.danger, backgroundColor: "rgba(239, 68, 68, 0.22)",
                        borderWidth: 1.6, borderDash: [],
                        fill: "-1", stack: "house_load", order: 1, spanGaps: false,
                        pointRadius: 0, pointHoverRadius: 4, yAxisID: "y",
                    },
                    { label: "Công suất dàn PV (W)", data: gt.labels.map(label => {const i = cp?.labels?.indexOf(label) ?? -1; return i >= 0 ? (cp.pv_input_power?.[i] ?? null) : null;}), borderColor: COLORS.primary, stack: "pv", order: 0, borderWidth: 1.6, borderDash: [4, 2], fill: false, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y" },
                    {
                        label: "Sạc/xả ròng ước tính (W)", data: this._alignBatteryFlow(gt.labels, "net_power"),
                        borderColor: COLORS.success, stack: "battery", order: 0,
                        borderWidth: 1.2, borderDash: [3, 3], fill: false,
                        pointRadius: 0, pointHoverRadius: 3, yAxisID: "y",
                    },
                ],
            },
            options,
        });
    }

    _clearEnergyChart() {
        this.charts.energy?.destroy();
        delete this.charts.energy;
        const canvas = this.refs.energy.el;
        canvas?.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
    }

    _renderEnergyChart() {
        if (typeof Chart === "undefined") return;
        const canvas = this.refs.energy.el;
        if (!canvas) return;
        const e = this.energyChartData;
        if (!e || !e.labels.length) {
            this._clearEnergyChart();
            this._showEmpty(canvas);
            return;
        }
        const range = this.state.energyRange;
        const useWh = ["realtime", "1h", "6h", "12h", "day", "yesterday"].includes(range);
        const unit = useWh ? "Wh" : "kWh";
        const toWh = value => value == null ? null : value * 1000;
        const displaySeries = values => useWh ? values.map(toWh) : values;
        const options = this._commonChartOptions();
        options.scales.x.stacked = true;
        if (["day", "yesterday"].includes(range)) options.scales.x.ticks.maxTicksLimit = 24;
        options.scales.y.stacked = true;
        options.scales.y.beginAtZero = true;
        options.scales.y.title = {display: true, text: `Điện năng (${unit})`, color: options.scales.y.ticks.color};
        options.plugins.tooltip.callbacks = {
            footer: items => {
                const index = items[0]?.dataIndex;
                if (index === undefined) return "";
                const total = e.total_kwh?.[index];
                return [total === null || total === undefined
                    ? "Tổng tiêu thụ: chưa có dữ liệu"
                    : `Tổng tiêu thụ: ${this.fmtNumber(useWh ? toWh(total) : total, 3)} ${unit}`];
            },
        };
        const data = {
            labels: e.labels,
            datasets: [
                {label: `Điện inverter cấp tải (${unit})`, data: displaySeries(e.inverter_kwh),
                 backgroundColor: COLORS.accent, stack: "consumption", borderSkipped: false},
                {label: `Điện lấy lưới (${unit})`, data: displaySeries(e.grid_kwh),
                 backgroundColor: COLORS.danger, stack: "consumption", borderRadius: 6, borderSkipped: false},
                {type: "line", label: `Điện PV thu được (${unit})`,
                 data: displaySeries(e.pv_kwh || e.labels.map(() => null)),
                 borderColor: COLORS.primary, backgroundColor: COLORS.primary,
                 stack: "pv", order: -1, borderWidth: 2.5,
                 pointRadius: 3, pointHoverRadius: 5, tension: 0.2,
                 fill: false, spanGaps: false},
            ],
        };
        if (this.charts.energy?.data) {
            this.charts.energy.data = data;
            this.charts.energy.options = options;
            this.charts.energy.update("none");
        } else {
            this.charts.energy = new Chart(canvas.getContext("2d"), {type: "bar", data, options});
        }
    }


    _renderTemperatureChart() {
        const canvas = this.refs.temperature.el;
        if (!canvas) return;
        const t = this.state.data.temperature;
        if (!t || !t.labels.length) { this._showEmpty(canvas); return; }
        const palette = [COLORS.danger, COLORS.warning, COLORS.success, COLORS.accent, COLORS.purple, COLORS.pink];
        const datasets = (t.series || []).map((s, i) => ({
            label: s.label, data: s.data,
            borderColor: palette[i % palette.length],
            backgroundColor: palette[i % palette.length] + "33",
            borderWidth: 1.8, fill: false, tension: 0.35, pointRadius: 0, pointHoverRadius: 4,
        }));
        const ctx = canvas.getContext("2d");
        this.charts.temperature = new Chart(ctx, {
            type: "line",
            data: { labels: t.labels.map(this._fmtLabel.bind(this)), datasets },
            options: this._commonChartOptions(),
        });
    }

    _alignBatteryFlow(labels, field) {
        const series = this.state.data.battery_flow || {labels: []};
        const values = new Map(series.labels.map((label, index) => [label, series[field]?.[index] ?? null]));
        return labels.map(label => {
            if (values.has(label)) return values.get(label);
            // Initial Live history has second buckets: MPPT and AC observations
            // can have different second labels even though backend paired them.
            if (series.bucket !== "second") return null;
            const at = Date.parse(label.replace(" ", "T") + "+07:00");
            const nearest = series.labels.map((source, index) => ({index,
                gap: Math.abs(Date.parse(source.replace(" ", "T") + "+07:00") - at)}))
                .filter(point => Number.isFinite(point.gap) && point.gap <= 10000)
                .sort((a,b) => a.gap - b.gap)[0];
            return nearest ? (series[field]?.[nearest.index] ?? null) : null;
        });
    }

    _renderBatteryChart() {
        const canvas = this.refs.battery.el;
        if (!canvas) return;
        const b = this.state.data.battery;
        if (!b || !b.labels.length) { this._showEmpty(canvas); return; }
        const ctx = canvas.getContext("2d");
        const isDark = this.state.theme === "dark";
        const tickColor = isDark ? "#cbd5e1" : "#475569";
        const gradientV = ctx.createLinearGradient(0, 0, 0, 280);
        gradientV.addColorStop(0, "rgba(34, 197, 94, 0.35)");
        gradientV.addColorStop(1, "rgba(34, 197, 94, 0.02)");
        this.charts.battery = new Chart(ctx, {
            type: "line",
            data: {
                labels: b.labels.map(this._fmtLabel.bind(this)),
                datasets: [
                    { label: "Điện áp pin (MPPT, V)", data: b.bat_voltage, borderColor: COLORS.success, backgroundColor: gradientV, borderWidth: 2, fill: true, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y" },
                    { label: "Dòng sạc/xả pin · ước tính (A)", data: this._alignBatteryFlow(b.labels, "net_current"), borderColor: COLORS.accent, borderWidth: 2, fill: false, tension: 0.35, pointRadius: 2, pointHoverRadius: 4, yAxisID: "y1" },
                ],
            },
            options: this._commonChartOptions({
                scales: {
                    x: this._commonChartOptions().scales.x,
                    y: { ...this._commonChartOptions().scales.y, position: "left", title: { display: true, text: "Điện áp (V)", color: tickColor } },
                    y1: { position: "right", ticks: { color: tickColor }, grid: { drawOnChartArea: false }, title: { display: true, text: "Dòng điện (A)", color: tickColor } },
                },
            }),
        });
    }

    _renderPvEfficiencyChart() {
        const canvas = this.refs.pvEfficiency.el;
        if (!canvas) return;
        const pv = this.state.data.pv_efficiency;
        if (!pv || !pv.labels.length) { this._showEmpty(canvas); return; }
        const ctx = canvas.getContext("2d");
        const isDark = this.state.theme === "dark";
        const tickColor = isDark ? "#cbd5e1" : "#475569";
        const gradientIn = ctx.createLinearGradient(0, 0, 0, 280);
        gradientIn.addColorStop(0, "rgba(255, 184, 0, 0.40)");
        gradientIn.addColorStop(1, "rgba(255, 184, 0, 0.02)");
        const gradientOut = ctx.createLinearGradient(0, 0, 0, 280);
        gradientOut.addColorStop(0, "rgba(30, 136, 229, 0.30)");
        gradientOut.addColorStop(1, "rgba(30, 136, 229, 0.02)");
        this.charts.pvEfficiency = new Chart(ctx, {
            type: "line",
            data: {
                labels: pv.labels.map(this._fmtLabel.bind(this)),
                datasets: [
                    { label: "Công suất PV vào (W)", data: pv.pv_input_power, borderColor: COLORS.primary, backgroundColor: gradientIn, borderWidth: 2, fill: true, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y" },
                    { label: "Đầu ra MPPT (V×I, W)", data: pv.charge_power, borderColor: COLORS.accent, backgroundColor: gradientOut, borderWidth: 2, fill: true, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y" },
                    { label: "Tỷ lệ MPPT/PV (%)", data: pv.efficiency, borderColor: COLORS.success, borderWidth: 1.6, borderDash: [4, 4], fill: false, tension: 0.3, pointRadius: 0, pointHoverRadius: 4, yAxisID: "y1" },
                ],
            },
            options: this._commonChartOptions({
                scales: {
                    x: this._commonChartOptions().scales.x,
                    y: { ...this._commonChartOptions().scales.y, position: "left", title: { display: true, text: "Công suất (W)", color: tickColor } },
                    y1: { position: "right", min: 0, ticks: { color: tickColor, callback: (v) => v + "%" }, grid: { drawOnChartArea: false }, title: { display: true, text: "Tỷ lệ số liệu MPPT/PV (%)", color: tickColor } },
                },
            }),
        });
    }

    _liveDistributionFromBuffer() {
        const devices = (this.state.data?.devices || []).filter(device => device.type === "grid_tie_inverter");
        const base = {labels:["Điện inverter cấp tải","Điện lấy lưới"],unit:"kWh",estimated:true,
            source:"realtime_power",time_range:"realtime",data:[null,null],percentages:[0,0],available:false,
            note:"Ước tính từ công suất trong khoảng trực tiếp; chờ đủ cặp mẫu inverter."};
        if (devices.length > 1) return {...base,note:"Chọn phạm vi một inverter để xem phân bổ trực tiếp."};
        const buf = this._rtBuffer, observations = new Map();
        for (let index=0;index<buf.labels.length;index++) {
            const label = buf.gt_observed_at[index];
            const at = label ? Date.parse(label.replace(" ","T")+"+07:00") : NaN;
            const output = buf.gt_output[index], grid = buf.gt_limiter[index];
            if (Number.isFinite(at) && output !== null && grid !== null && Number.isFinite(output) && Number.isFinite(grid))
                observations.set(at,{at,output,grid});
        }
        const points = [...observations.values()].sort((a,b)=>a.at-b.at);
        let output=0,grid=0,covered=0;
        for (let index=1;index<points.length;index++) {
            const before=points[index-1], after=points[index], seconds=(after.at-before.at)/1000;
            if (!(seconds>0 && seconds<=300)) continue;
            output+=Math.max(0,(before.output+after.output)/2)*seconds/3600000;
            grid+=Math.max(0,(before.grid+after.grid)/2)*seconds/3600000;
            covered+=seconds;
        }
        const total=output+grid, duration=points.length>1 ? (points.at(-1).at-points[0].at)/1000 : 0;
        return {...base,data:covered?[output,grid]:[null,null],available:covered>0,
            percentages:total>0?[output/total*100,grid/total*100]:[0,0],
            coverage_pct:duration?covered/duration*100:0,
            note:covered ? `Ước tính từ công suất · khoảng trực tiếp ${Math.round(duration/60)} phút · độ phủ ${Math.round(covered/duration*100)}%`
                : base.note};
    }

    get distributionInfo() {
        return this.state.timeRange === "realtime" ? this._liveDistributionFromBuffer() : this.state.data?.distribution;
    }
    get distributionSubtitle() {
        const d=this.distributionInfo;
        if (!d) return "Chưa có dữ liệu phân bổ.";
        return (d.note || "Điện năng trong khoảng đã chọn.") +
            (d.estimated && d.coverage_pct !== undefined && d.time_range !== 'realtime'
                ? ` Độ phủ ${Math.round(d.coverage_pct)}%.` : "");
    }

    _renderDistributionChart() {
        const canvas = this.refs.distribution.el;
        if (!canvas) return;
        const d = this.distributionInfo;
        if (!d || d.available === false || !d.data.length || d.data.every((v) => !v)) {
            this.charts.distribution?.destroy();
            delete this.charts.distribution;
            this._showEmpty(canvas);
            return;
        }
        const existing = this.charts.distribution;
        if (existing) {
            const unchanged = d.data.length === existing.data.datasets[0].data.length
                && d.data.every((value,index) => value === existing.data.datasets[0].data[index])
                && d.labels.every((label,index) => label === existing.data.labels[index]);
            if (unchanged) return;
            existing.data.labels = [...d.labels];
            existing.data.datasets[0].data = [...d.data];
            if (this.state.timeRange === "realtime") existing.options.animation = false;
            existing.update("none");
            return;
        }
        const ctx = canvas.getContext("2d");
        this.charts.distribution = new Chart(ctx, {
            type: "doughnut",
            data: {
                labels: [...d.labels],
                datasets: [{
                    data: [...d.data],
                    backgroundColor: [COLORS.accent, COLORS.danger],
                    borderWidth: 0,
                    hoverOffset: 8,
                }],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                cutout: "65%",
                animation: this.state.timeRange === "realtime" ? false : {duration:300},
                plugins: {
                    legend: { position: "bottom", labels: { color: this.state.theme === "dark" ? "#cbd5e1" : "#475569", usePointStyle: true, padding: 14, font: { size: 11 } } },
                    tooltip: {
                        callbacks: {
                            label: (c) => {
                                const value = Number(c.parsed || 0);
                                const total = c.dataset.data.reduce(
                                    (sum, item) => sum + Number(item || 0), 0);
                                const percent = total > 0 ? value / total * 100 : 0;
                                const kwh = value.toLocaleString("vi-VN", {
                                    minimumFractionDigits: 0,
                                    maximumFractionDigits: 6,
                                });
                                return ` ${c.label}: ${kwh} kWh (${Number(percent).toFixed(1)}%)`;
                            },
                        },
                    },
                },
            },
        });
    }

    _renderHeatmapChart() {
        const canvas = this.refs.heatmap?.el;
        if (!canvas) return;
        const hm = this._heatmapData;
        canvas.hidden = !hm;
        if (!hm) return;
        if (!hm.days.length) { this._showEmpty(canvas); return; }
        const metricData = hm.series?.[this.state.heatmapMetric] || hm;
        const values = metricData.values || [];

        // Set canvas resolution to match CSS size (fix blurry/small rendering)
        const rect = canvas.parentElement.getBoundingClientRect();
        const dpr = window.devicePixelRatio || 1;
        if (rect.width <= 0 || rect.height <= 0) return;
        const cssW = rect.width;
        const cssH = rect.height;
        canvas.width = Math.floor(cssW * dpr);
        canvas.height = Math.floor(cssH * dpr);
        canvas.style.width = cssW + "px";
        canvas.style.height = cssH + "px";

        const ctx = canvas.getContext("2d");
        ctx.scale(dpr, dpr);

        const isDark = this.state.theme === "dark";
        const bg = isDark ? "#131c2e" : "#f8fafc";
        const textColor = isDark ? "#94a3b8" : "#64748b";
        const labelW = 40;
        const paddingTop = 22;
        const paddingBottom = 24;
        const availH = cssH - paddingTop - paddingBottom;
        const cellW = Math.floor((cssW - labelW) / 24);
        const cellH = availH / hm.days.length;
        const minColorW = 5;
        const maxVal = Math.max(metricData.max_val || 0, minColorW);
        this._heatmapLayout = {
            cssW, cssH, labelW, paddingTop, cellW, cellH,
            days: hm.days, hours: hm.hours, values,
        };

        ctx.clearRect(0, 0, cssW, cssH);
        ctx.fillStyle = bg;
        ctx.fillRect(0, 0, cssW, cssH);

        // Hour labels
        ctx.fillStyle = textColor;
        ctx.font = "10px Inter, system-ui, sans-serif";
        ctx.textAlign = "center";
        for (let h = 0; h < 24; h += 3) {
            ctx.fillText(`${h}h`, labelW + h * cellW + cellW / 2, 14);
        }

        const heatmapColor = {
            grid_out: "30,136,229",
            pv_input: "255,184,0",
            total_load: "139,92,246",
        }[this.state.heatmapMetric] || "30,136,229";

        // Day rows
        hm.days.forEach((day, di) => {
            const y = paddingTop + di * cellH;
            ctx.fillStyle = textColor;
            ctx.textAlign = "right";
            ctx.font = "9px Inter, system-ui, sans-serif";
            ctx.fillText(day.slice(5), labelW - 4, y + cellH - 2);

            hm.hours.forEach((h, hi) => {
                const val = (values[di] || [])[hi] || 0;
                const intensity = Math.min((val - minColorW) / Math.max(maxVal - minColorW, 1), 1);
                ctx.fillStyle = val >= minColorW
                    ? `rgba(${heatmapColor},${0.15 + intensity * 0.85})`
                    : (isDark ? "rgba(30,42,60,0.5)" : "rgba(226,232,240,0.5)");
                ctx.fillRect(labelW + hi * cellW + 1, y + 1, cellW - 2, cellH - 2);
            });
        });

        // Legend bar
        const lgY = cssH - 14;
        const lgX = cssW - 120;
        for (let i = 0; i <= 10; i++) {
            const t = i / 10;
            ctx.fillStyle = `rgba(${heatmapColor},${0.15 + t * 0.85})`;
            ctx.fillRect(lgX + i * 10, lgY, 10, 8);
        }
        ctx.fillStyle = textColor;
        ctx.font = "9px Inter";
        ctx.textAlign = "left";
        ctx.fillText(`${minColorW}W`, lgX - 2, lgY + 8);
        ctx.textAlign = "right";
        ctx.fillText(`${maxVal}W`, lgX + 112, lgY + 8);
    }

    get heatmapMetricInfo() {
        return HEATMAP_METRICS.find((metric) => metric.key === this.state.heatmapMetric)
            || HEATMAP_METRICS[0];
    }

    get heatmapTitle() {
        return `Bản đồ nhiệt ${this.heatmapMetricInfo.title} (24 giờ × 30 ngày)`;
    }

    get heatmapDescription() {
        return this.heatmapMetricInfo.description;
    }

    get heatmapTooltipStyle() {
        const tooltip = this.state.heatmapTooltip;
        return tooltip ? `left: ${tooltip.left}px; top: ${tooltip.top}px` : "";
    }

    _showEmpty(canvas) {
        const ctx = canvas.getContext("2d");
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.fillStyle = "#94a3b8";
        ctx.font = "13px Inter, system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(_t("Chưa có dữ liệu trong khoảng thời gian này"), canvas.width / 2, canvas.height / 2);
    }

    // ------------------------------------------------------------------
    // Helpers / formatters
    // ------------------------------------------------------------------
    _fmtLabel(s) {
        if (!s) return "";
        const range = this.state.timeRange;
        if (range === "realtime") return s.slice(11, 16);
        if (["3month", "6month", "1year", "5year"].includes(range)) return s.length > 10 ? s.slice(0, 10) : s;
        if (range === "1month" || range === "1week") return s.slice(5, 16);
        return s.slice(11, 16);
    }

    fmtNumber(v, digits = 2) {
        if (v === null || v === undefined) return "—";
        return Number(v).toLocaleString("vi-VN", { minimumFractionDigits: 0, maximumFractionDigits: digits });
    }

    fmtMoney(v) {
        if (v === null || v === undefined) return "—";
        return Number(v).toLocaleString("vi-VN", { maximumFractionDigits: 0 });
    }

    get refreshLabel() {
        if (this.state.timeRange === "realtime") return this.liveRefreshLabel;
        return this.state.chartsUpdatedAt?.toLocaleTimeString("vi-VN") ?? "—";
    }

    get hasData() {
        return !!this.state.data;
    }

    get liveRefreshLabel() {
        return this.state.lastLiveAt == null ? "—" : new Date(this.state.lastLiveAt).toLocaleTimeString("vi-VN");
    }

    onDeviceClick(deviceId) {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "smartsolar.device",
            res_id: deviceId,
            views: [[false, "form"]],
            target: "current",
        });
    }

    onOpenSystems() {
        this.action.doAction("smartsolar.action_smartsolar_system");
    }

    deviceTypeLabel(type) {
        if (type === "grid_tie_inverter") return "Inverter";
        if (type === "charge_power") return "Sạc MPPT";
        return type || "";
    }

    // ------------------------------------------------------------------
    // Live Status computed properties
    // ------------------------------------------------------------------
    get connectionBatteries() {
        return (this.state.data?.bms || []).filter(battery =>
            !this.state.systemId || battery.system_id === this.state.systemId);
    }

    get connectionTotals() {
        const kpi = this.state.data?.kpi;
        const batteries = this.connectionBatteries;
        return {
            total: (kpi?.total_devices || 0) + batteries.length,
            online: (kpi?.online_devices || 0) + batteries.filter(b => b.status === "online").length,
            offline: (kpi?.offline_devices || 0) + batteries.filter(b => b.status === "offline").length,
            stale: batteries.filter(b => b.status === "stale").length,
        };
    }

    get onlinePercent() {
        const { total, online } = this.connectionTotals;
        return total > 0 ? Math.round(online / total * 100) : 0;
    }

    get selfConsumptionPct() { return this.state.data?.kpi?.self_consumption_pct || 0; }
    get gridDependencyPct() { return this.state.data?.kpi?.grid_dependency_pct ?? null; }
    get yieldKwhPerKwp() { return this.state.data?.kpi?.yield_kwh_per_kwp || 0; }
    get co2Trees() { return this.state.data?.kpi?.co2_trees || 0; }

    // ------------------------------------------------------------------
    // Environment (thời tiết) — chỉ hiển thị khi module môi trường có cài
    // ------------------------------------------------------------------
    get weather() { return this.state.data?.environment || { available: false }; }
    get hasEnvironment() { return !!this.weather.available; }

    get weatherIcon() {
        // Ánh xạ mã thời tiết WMO -> icon FontAwesome.
        const code = this.weather.weather_code;
        if (code === 0) return "fa-sun-o";
        if (code >= 1 && code <= 2) return "fa-cloud";
        if (code === 3) return "fa-cloud";
        if (code >= 45 && code <= 48) return "fa-align-justify";   // sương mù
        if (code >= 51 && code <= 67) return "fa-tint";            // mưa phùn/mưa
        if (code >= 71 && code <= 77) return "fa-snowflake-o";     // tuyết
        if (code >= 80 && code <= 82) return "fa-umbrella";        // mưa rào
        if (code >= 95) return "fa-bolt";                          // dông
        return "fa-thermometer-half";
    }

    // ------------------------------------------------------------------

    get performanceAlertLevel() {
        const dev = this.state.data?.kpi?.perf_deviation_pct || 0;
        if (this.state.data?.kpi?.perf_alert) return dev < -40 ? "critical" : "warning";
        return "none";
    }

    formatTodayPeak(peak) {
        if (!peak?.time || peak.power_w === null || peak.power_w === undefined) return "—";
        return `${peak.time} (${Math.round(peak.power_w)} W)`;
    }

    get pvPeakPowerLabel() {
        return this.formatTodayPeak(this.state.data?.kpi?.pv_peak);
    }

    get loadPeakPowerLabel() {
        return this.formatTodayPeak(this.state.data?.kpi?.load_peak);
    }

    get hotDeviceCount() {
        const alert = this.state.data?.kpi?.temperature_alert || 60;
        return this.liveTemperatureDevices.filter(d => d.temperature >= alert).length;
    }

    get totalDevicePowerW() {
        return (this.state.data?.devices || []).reduce((s, d) => s + (d.power || 0), 0);
    }

    get liveTemperatureDevices() {
        return (this.state.data?.devices || []).filter(d => d.is_online && Number.isFinite(d.temperature));
    }

    get maxDeviceTemp() {
        const temps = this.liveTemperatureDevices.map(d => d.temperature);
        return temps.length ? Math.max(...temps) : null;
    }

    get avgDeviceTemp() {
        const devs = this.liveTemperatureDevices;
        if (!devs.length) return null;
        return devs.reduce((s, d) => s + d.temperature, 0) / devs.length;
    }

    get hottestDeviceName() {
        const devs = this.liveTemperatureDevices;
        if (!devs.length) return "—";
        return devs.reduce((a, b) => (a.temperature || 0) >= (b.temperature || 0) ? a : b).name || "—";
    }

    get offlineDeviceNames() {
        const offline = [...(this.state.data?.devices || []), ...this.connectionBatteries]
            .filter(d => d.status === "offline");
        if (!offline.length) return this.connectionState === "waiting" ? "Đang chờ dữ liệu" : "Không có";
        return offline.map(d => d.name).join(", ");
    }

    get connectionState() {
        const { online, offline, stale, total } = this.connectionTotals;
        if (offline && offline === total) return "offline";
        if (stale || (online && offline)) return "partial";
        if (online) return "online";
        return "waiting";
    }

    get connectionLabel() {
        return {online: "Đang nhận dữ liệu",
            partial: this.connectionTotals.offline ? "Một phần mất kết nối" : "Có dữ liệu cũ",
            offline: "Mất kết nối", waiting: "Đang chờ dữ liệu"}[this.connectionState];
    }

    get chartUpdateLabel() {
        if (this.state.timeRange === "realtime") {
            return this.connectionLabel;
        }
        return this.state.autoRefresh ? "Tự cập nhật" : "Đã tạm dừng tự cập nhật";
    }

    get currentRangeLabel() {
        const r = this.timeRanges.find(t => t.key === this.state.timeRange);
        return r ? r.label : this.state.timeRange;
    }

    get selectedSystemName() {
        if (!this.state.systemId) return "Tất cả hệ thống";
        const sys = (this.state.data?.systems || []).find(s => s.id === this.state.systemId);
        return sys ? sys.name : "—";
    }

    // Realtime energy values (cập nhật từ bus)
    _latestLiveReading(type) {
        let latest;
        for (const device of this.state.data?.devices || []) {
            if (device.type !== type || !device.is_online) continue;
            const frame = this._deviceRealtime?.get(device.id);
            if (frame && (!latest || frame.receivedAt >= latest.receivedAt)) latest = frame;
        }
        return latest;
    }

    get liveInverter() { return this._latestLiveReading("grid_tie_inverter"); }
    get liveCharger() { return this._latestLiveReading("charge_power"); }
    get realtimeGridOutW() { return this.liveInverter?.output_power ?? null; }
    get realtimeGridInW() { return this.liveInverter?.limiter_power ?? null; }
    get realtimePvW() { return this.liveCharger?.pv_input_power ?? this.liveCharger?.charge_power ?? null; }
    get realtimeBatteryFlow() {
        const counts = type => (this.state.data?.devices || []).filter(device => device.type === type).length;
        const sameSystem = !this._rt.inverter_system || !this._rt.charger_system
            || this._rt.inverter_system === this._rt.charger_system;
        return SystemOverview.estimateBatteryFlow({
            bat_v: this._rt.bat_v, charger_a: this._rt.bat_a, solar_w: this._rt.pv_w,
            acout_w: this._rt.grid_out_w, charger_seen: this._rt.charger_seen,
            inverter_seen: this._rt.inverter_seen, charger_at: this._rt.charger_at,
            inverter_at: this._rt.inverter_at,
            scope_supported: sameSystem && counts('charge_power') <= 1 && counts('grid_tie_inverter') <= 1,
        });
    }
    get realtimeChargeW() { return this.realtimeBatteryFlow.net; }
    get realtimeBatV() { return this._rt?.bat_v ?? null; }
    get realtimeBatA() { return this.realtimeBatteryFlow.current; }
    get realtimeMpptA() { return this._rt?.bat_a ?? null; }
    get realtimeBatStatus() {
        const watts = this.realtimeBatteryFlow.net;
        if (watts === null) return "— Thiếu mẫu đồng thời";
        if (watts > 5) return "⬆ Sạc · ước tính";
        if (watts < -5) return "⬇ Xả · ước tính";
        return "— Cân bằng · ước tính";
    }

}

registry.category("actions").add("smartsolar_dashboard", SmartSolarDashboard);
