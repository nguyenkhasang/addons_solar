/** @odoo-module **/

import { Component, onMounted, onPatched, onWillUnmount, useEffect, useRef, useState } from "@odoo/owl";

const SCENE_DASH_PERIOD = 25; // SVG dash pattern: 1 unit of stroke followed by a 24-unit gap.
const SCENE_GRID_IMPORT_THRESHOLD_W = 10;

export class SystemOverview extends Component {
    static template = "smartsolar.SystemOverview";
    static FLOW_THRESHOLD_W = 1;
    static props = {
        kpi: { type: Object, optional: true },
        devices: { type: Array, optional: true },
        theme: { type: String, optional: true },
        batteries: { type: Array, optional: true },
        showDiagram: { type: Boolean, optional: true },
        viewMode: { type: String, optional: true },
        showBms: { type: Boolean, optional: true },
        compact: { type: Boolean, optional: true },
        chargerLive: { type: Boolean, optional: true },
        inverterLive: { type: Boolean, optional: true },
        onUpdate: { type: Function, optional: true },
    };

    setup() {
        this.state = useState({
            now: Date.now(),
            solar_w: 0,
            solar_v: 0,
            solar_a: 0,
            grid_w: 0,
            grid_v: null,
            bat_w: null,
            bat_flow_w: null,
            bat_v: 0,
            bat_a: null,
            charger_a: null,
            charger_w: null,
            inverter_at: "",
            charger_at: "",
            inverter_seen: false,
            charger_seen: false,
            home_w: 0,
            acout_w: 0,
        });
        this._setupSceneAnimation();
        let bmsClock;
        onWillUnmount(() => clearInterval(bmsClock));
        onMounted(() => {
            if (this.props.showBms !== false || this.props.showDiagram !== false) {
                bmsClock = setInterval(() => { this.state.now = Date.now(); }, 1000);
            }
            this._syncFromProps();
            if (this.props.onUpdate) {
                this.props.onUpdate(this);
            }
        });
    }

    _setupSceneAnimation() {
        const wires = useRef("sceneWires");
        const phaseByPath = new WeakMap();
        let paths = [];
        let frame = null;
        let lastTime = null;
        let motion;

        const draw = (now) => {
            const seconds = lastTime === null ? 0 : Math.min(now - lastTime, 50) / 1000;
            lastTime = now;
            for (const { path, speed } of paths) {
                const phase = ((phaseByPath.get(path) ?? 0) + speed * seconds) % SCENE_DASH_PERIOD;
                phaseByPath.set(path, phase);
                path.setAttribute("stroke-dashoffset", -phase);
            }
            frame = requestAnimationFrame(draw);
        };
        const stop = () => {
            if (frame !== null) cancelAnimationFrame(frame);
            frame = null;
            lastTime = null;
        };
        const sync = () => {
            if (!motion || motion.matches || !wires.el) {
                paths = [];
                stop();
                return;
            }
            paths = Array.from(wires.el.querySelectorAll(".ss_3d_pulse"), (path) => ({
                path,
                speed: Number(path.dataset.flowSpeed),
            }));
            if (!paths.length) stop();
            else if (frame === null) frame = requestAnimationFrame(draw);
        };
        useEffect((scene) => {
            if (!scene) return;
            motion = window.matchMedia("(prefers-reduced-motion: reduce)");
            motion.addEventListener("change", sync);
            sync();
            return () => {
                motion.removeEventListener("change", sync);
                motion = undefined;
                paths = [];
                stop();
            };
        }, () => [wires.el]);
        onPatched(sync);
    }

    _syncFromProps() {
        const kpi = this.props.kpi || {};
        this.state.acout_w = Number(kpi.current_power_kw || 0) * 1000;
        this.state.home_w = this.state.acout_w;
    }

    updateFromRealtime(msg) {
        if (msg.device_type === "grid_tie_inverter") {
            this.state.inverter_seen = true;
            this.state.inverter_at = msg.label || "";
            this.state.acout_w = msg.output_power ?? null;
            this.state.grid_w = msg.limiter_power ?? null;
            this.state.grid_v = msg.ac_voltage ?? null;
            this.state.home_w = this.state.acout_w == null || this.state.grid_w == null
                ? null : this.state.acout_w + this.state.grid_w;
            this._updateBatteryFlow();
        }
        if (msg.device_type === "charge_power") {
            this.state.charger_seen = true;
            this.state.charger_at = msg.label || "";
            // charge_power is PV input (Vpv * Ipv), not MPPT DC output.
            this.state.solar_w = msg.pv_input_power ?? msg.charge_power ?? null;
            this.state.solar_v = msg.pv_voltage ?? null;
            this.state.solar_a = msg.pv_current ?? null;
            this.state.bat_v = msg.bat_voltage ?? null;
            const current = msg.bat_current;
            this.state.charger_a = current == null || !Number.isFinite(Number(current))
                ? null : Number(current);
            this._updateBatteryFlow();
        }
    }

    static estimateBatteryFlow(snapshot) {
        const voltage = Number(snapshot.bat_v);
        const current = snapshot.charger_a;
        const gross = voltage > 0 && current != null && Number.isFinite(Number(current))
            ? voltage * Number(current) : null;
        const parse = label => Date.parse((label || "").replace(" ", "T") + "+07:00");
        const chargerAt = parse(snapshot.charger_at), inverterAt = parse(snapshot.inverter_at);
        const aligned = !Number.isFinite(chargerAt) || !Number.isFinite(inverterAt)
            || Math.abs(chargerAt - inverterAt) <= 10000;
        const supported = snapshot.scope_supported !== false;
        const available = snapshot.charger_seen && snapshot.inverter_seen && aligned && supported;
        const net = available ? (gross ?? Number(snapshot.solar_w || 0)) - Number(snapshot.acout_w || 0) : null;
        return {gross, net, current: net !== null && voltage > 0 ? net / voltage : null, aligned, supported};
    }

    _updateBatteryFlow() {
        const counts = type => (this.props.devices || []).filter(device => device.type === type).length;
        const snapshot = {...this.state, scope_supported: counts('charge_power') <= 1 && counts('grid_tie_inverter') <= 1};
        const flow = SystemOverview.estimateBatteryFlow(snapshot);
        this.state.charger_w = flow.gross;
        this.state.bat_flow_w = flow.net;
        this.state.bat_w = flow.net === null ? null : Math.abs(flow.net);
        this.state.bat_a = flow.current;
    }

    get bmsCards() {
        const now = this.state.now ?? Date.now();
        return (this.props.batteries || []).map(b => {
            const age = b.timestamp ? Math.max(0, (now - Date.parse(b.timestamp)) / 1000) : Infinity;
            const status = age > b.offline_seconds ? "OFFLINE" : age >= b.stale_seconds ? "STALE" : "ONLINE";
            const readings = b.cells || [];
            const cells = readings.filter(value => typeof value === "number" && Number.isFinite(value));
            const min = b.cell_min_voltage ?? (cells.length ? Math.min(...cells) : null);
            const max = b.cell_max_voltage ?? (cells.length ? Math.max(...cells) : null);
            const delta = b.cell_delta_voltage ?? (min === null || max === null ? null : max - min);
            const minIndex = readings.indexOf(min);
            const maxIndex = readings.indexOf(max);
            const flowClass = {"Đang sạc": "charging", "Đang xả": "discharging"}[b.flow_status] || "";
            return { ...b, status,
                statusLabel: {ONLINE: "Đang kết nối", STALE: "Dữ liệu cũ", OFFLINE: "Mất kết nối"}[status],
                flowClass: status === "ONLINE" ? flowClass : "",
                cell_min_voltage: min, cell_max_voltage: max,
                cell_min_index: b.cell_min_index ?? (min === null || minIndex < 0 ? null : minIndex + 1),
                cell_max_index: b.cell_max_index ?? (max === null || maxIndex < 0 ? null : maxIndex + 1),
                cell_delta_mv: delta === null ? null : delta * 1000,
                ageLabel: Number.isFinite(age) ? `${Math.floor(age)} giây trước` : "Chưa có mẫu" };
        });
    }
    fmtBms(value, digits = 3) {
        return value == null || !Number.isFinite(Number(value)) ? "—" : Number(value).toFixed(digits);
    }
    cellLabel(index) { return String(index + 1).padStart(2, "0"); }

    get batteryNote() {
        if (this.diagram.bat_flow_w === null) return "Cần dữ liệu của cả MPPT và inverter.";
        return this.state.charger_w === null
            ? "Ước tính từ PV trừ đầu ra inverter; chưa trừ tổn hao bộ sạc và inverter."
            : "Ước tính từ điện áp × dòng MPPT do thiết bị gửi, trừ AC OUT. Chưa đối chiếu BMS hoặc xác minh độ chính xác dòng MPPT; chưa tính tổn hao inverter.";
    }
    get is3dView() {
        return this.props.viewMode === "3d" || this.props.viewMode === "3d2";
    }

    get sceneConfig() {
        if (this.props.viewMode === "3d2") {
            return {
                image: "/smartsolar_dashboard/static/src/img/solar_house_3d2.webp",
                viewBox: "0 0 1344 756",
                width: 1344,
                height: 756,
                paths: {
                    solar: "M 820 310 C 815 315 808 324 805 334 C 802 344 804 354 808 362 C 813 370 813 380 811 390 C 809 400 812 411 813 421",
                    grid: "M 262 324 L 262 348 C 262 362 268 372 280 376 C 292 380 306 374 324 367 C 344 359 362 357 382 352 C 398 348 410 348 416 345",
                    home: "M 800 488 L 800 500 C 800 510 795 518 786 521 C 774 524 758 519 742 518 C 720 516 700 514 680 512 C 662 510 644 511 630 509",
                    battery: "M 822 488 L 825 504 C 826 512 829 520 837 524 C 843 528 850 529 855 528",
                },
            };
        }
        return {
            image: this.props.theme === "dark"
                ? "/smartsolar_dashboard/static/src/img/solar_house.webp"
                : "/smartsolar_dashboard/static/src/img/solar_house_light.webp",
            viewBox: "0 0 1200 800",
            width: 1200,
            height: 800,
            paths: {
                solar: "M 783 336 L 776 362 L 755 374 L 755 417",
                grid: "M 136 226 L 139 329 Q 139 337 147 337 L 675 351 Q 702 352 730 359 Q 742 362 742 377 L 742 417",
                home: "M 754 505 L 754 544 L 717 564 L 595 556 L 516 539 L 499 525",
                battery: "M 776 505 L 776 534 L 799 550 L 806 550",
            },
        };
    }

    get sampleTimesNote() {
        const times = [];
        if (this.state.charger_at) times.push(`MPPT: ${this.state.charger_at}`);
        if (this.state.inverter_at) times.push(`Inverter: ${this.state.inverter_at}`);
        return times.join(" · ");
    }
    get samplesMisaligned() {
        // Bus labels are emitted in UTC+7; do not parse them in browser local time.
        const parse = label => Date.parse(label.replace(" ", "T") + "+07:00");
        const charger = parse(this.state.charger_at);
        const inverter = parse(this.state.inverter_at);
        return Number.isFinite(charger) && Number.isFinite(inverter)
            && Math.abs(charger - inverter) > 10000;
    }

    get controllerDifferenceW() {
        return this.state.charger_w === null ? null : this.state.solar_w - this.state.charger_w;
    }

    fmtW(v) {
        if (v == null) return "—";
        return Math.round(v || 0).toLocaleString("vi-VN");
    }
    fmtV(v) {
        if (v == null) return "—";
        return (v || 0).toFixed(1);
    }
    fmtA(v) {
        if (v == null) return "—";
        return (v || 0).toFixed(1);
    }
    isPowerActive(v) {
        return Math.abs(v || 0) >= SystemOverview.FLOW_THRESHOLD_W;
    }
    flowStyle(power) {
        const watts = Math.abs(power || 0);
        const ratio = Math.min(watts / 3000, 1);
        const duration = 1.55 - ratio * 0.9;
        const opacity = 0.35 + ratio * 0.65;
        const glow = 6 + ratio * 18;
        const particleSize = (4 + ratio * 3) * 2;
        const particleGap = 14 - ratio * 4;
        const particleGap2 = particleGap * 2;
        return [
            `--ov-flow-duration: ${duration.toFixed(2)}s`,
            `--ov-flow-delay: -${(duration / 2).toFixed(2)}s`,
            `--ov-flow-opacity: ${opacity.toFixed(2)}`,
            `--ov-flow-glow: ${glow.toFixed(0)}px`,
            `--ov-particle-size: ${particleSize.toFixed(1)}px`,
            `--ov-particle-gap: ${particleGap.toFixed(1)}px`,
            `--ov-particle-gap-neg: -${particleGap.toFixed(1)}px`,
            `--ov-particle-gap-2: ${particleGap2.toFixed(1)}px`,
            `--ov-particle-gap-2-neg: -${particleGap2.toFixed(1)}px`,
            `--ov-particle-tail-1: ${(particleSize * -0.22).toFixed(1)}px`,
            `--ov-particle-tail-2: ${(particleSize * -0.38).toFixed(1)}px`,
        ].join("; ");
    }

    get diagram() {
        const charger = this.props?.chargerLive !== false;
        const inverter = this.props?.inverterLive !== false;
        const power = this.state;
        return {
            solar_w: charger ? power.solar_w : null,
            solar_v: charger ? power.solar_v : null,
            solar_a: charger ? power.solar_a : null,
            bat_v: charger ? power.bat_v : null,
            charger_a: charger ? power.charger_a : null,
            grid_w: inverter ? power.grid_w : null,
            grid_v: inverter ? power.grid_v : null,
            home_w: inverter ? power.home_w : null,
            acout_w: inverter ? power.acout_w : null,
            bat_w: charger && inverter ? power.bat_w : null,
            bat_a: charger && inverter ? power.bat_a : null,
            bat_flow_w: charger && inverter ? power.bat_flow_w : null,
        };
    }

    get solarActive() { return this.isPowerActive(this.diagram.solar_w); }
    get gridActive() { return this.isPowerActive(this.diagram.grid_w); }
    get batActive() { return this.isPowerActive(this.diagram.bat_w); }
    get homeActive() { return this.isPowerActive(this.diagram.home_w); }
    get gridReverse() { return (this.diagram.grid_w || 0) < 0; }
    get batReverse() { return (this.diagram.bat_flow_w || 0) < 0; }
    sceneFlowSpeed(power, reverse) {
        const watts = Math.min(Math.abs(power), 3000);
        // A logarithmic scale keeps low-power flows visible without speeding up high-power flows too far.
        const strength = Math.log1p(watts / 25) / Math.log1p(3000 / 25);
        const speed = 8 + 76 * strength ** 1.45;
        return reverse ? -speed : speed;
    }

    get sceneMetrics() {
        const { solar_w, solar_v, grid_w, grid_v, acout_w, home_w, bat_flow_w } = this.diagram;
        const scene = this.sceneConfig;
        const batteries = this.bmsCards;
        const measuredBatteryPower = batteries.length
            && batteries.every(b => b.status === "ONLINE" && Number.isFinite(b.power))
            ? batteries.reduce((total, b) => total + b.power, 0) : null;
        const batteryPower = measuredBatteryPower ?? bat_flow_w;
        const estimated = measuredBatteryPower === null && batteryPower !== null;
        const batteryDischarging = batteryPower < 0;
        const batteryLabel = this.isPowerActive(batteryPower)
            ? (batteryDischarging ? "Xả pin" : "Sạc pin") : "Công suất pin";
        return [
            {
                key: "solar", label: "Pin mặt trời", power: solar_w, voltage: solar_v, voltageLabel: "Điện áp PV",
                path: scene.paths.solar,
            },
            {
                key: "grid", label: this.gridReverse ? "Đẩy lên lưới" : "Lấy lưới", power: grid_w,
                voltage: grid_v, voltageLabel: "Điện áp AC",
                path: this.gridReverse || grid_w > SCENE_GRID_IMPORT_THRESHOLD_W
                    ? scene.paths.grid : null,
                reverse: this.gridReverse,
            },
            { key: "inverter", label: "Hòa lưới", power: acout_w },
            {
                key: "home", label: "Tải nhà", power: home_w,
                path: scene.paths.home,
            },
            {
                key: "battery",
                label: estimated ? `${batteryLabel} · ước tính` : batteryLabel,
                power: batteryPower, batteries,
                path: scene.paths.battery, reverse: batteryDischarging,
                note: measuredBatteryPower === null
                    ? `Chưa có đủ số đo mới từ JK BMS. ${this.batteryNote}`
                    : "Công suất theo số đo của JK BMS.",
            },
        ];
    }
    get inverterSource() {
        const diagram = this.diagram;
        const flows = [
            { source: "solar", watts: Math.abs(diagram.solar_w || 0) },
            { source: "grid", watts: Math.abs(diagram.grid_w || 0) },
            { source: "battery", watts: Math.max(0, -(diagram.bat_flow_w || 0)) },
        ].filter((flow) => flow.watts >= SystemOverview.FLOW_THRESHOLD_W);
        if (!flows.length) return "";
        flows.sort((a, b) => b.watts - a.watts);
        return flows[0].source;
    }
    get inverterActive() {
        return this.solarActive || this.gridActive || this.batActive || this.homeActive;
    }
}
