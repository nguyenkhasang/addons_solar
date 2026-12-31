const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { JSDOM } = require('jsdom');

const root = path.resolve(__dirname, '../..');
const components = path.join(root, 'smartsolar_dashboard/static/src/components');
const odoo = process.env.ODOO_PROJECT_DIR || path.join(root, '../odoo-19.0');

test('3D layouts place energy and status independently', () => {
    const dom = new JSDOM('');
    try {
        const xml = new dom.window.DOMParser().parseFromString(
            fs.readFileSync(path.join(components, 'dashboard/dashboard.xml'), 'utf8'), 'text/xml'
        );
        const grid = xml.querySelector('.ss_ops_grid');
        const scene = grid.querySelector('.ss_overview_container SystemOverview');
        assert.equal(scene.getAttribute('chargerLive'), '!!liveCharger');
        assert.equal(scene.getAttribute('inverterLive'), '!!liveInverter');
        const children = [...grid.children];
        const status = children.find(child => child.classList.contains('ss_status_panel'));
        const energyInside = children.find(child => child.getAttribute('t-call') === 'smartsolar.DashboardEnergySummary');
        const energyBefore = grid.previousElementSibling;
        assert.equal(grid.getAttribute('t-att-class'), "{ ss_ops_3d2: state.viewMode === '3d2' }");
        assert.equal(energyInside.getAttribute('t-if'), "state.viewMode === '3d2'");
        assert(children.indexOf(energyInside) < children.indexOf(status));
        assert.equal(energyBefore.getAttribute('t-call'), 'smartsolar.DashboardEnergySummary');
        assert.equal(energyBefore.getAttribute('t-if'), "state.viewMode === '3d'");
        const tempDetails = xml.querySelector('.ss_status_temp_collapse');
        assert.equal(tempDetails.getAttribute('t-if'), "state.viewMode === '3d2'");
        assert(!tempDetails.hasAttribute('open'));
        assert.equal(tempDetails.querySelector('summary').textContent.trim(), 'Nhiệt độ');
        const legacyTemp = [...xml.querySelectorAll('t')].find(el => el.getAttribute('t-if') === "state.viewMode !== '3d2'");
        assert(legacyTemp.textContent.includes('Nhiệt độ'));
        const bmsPanel = [...xml.querySelectorAll('SystemOverview')].find(el => el.getAttribute('showDiagram') === 'false');
        assert.equal(bmsPanel.getAttribute('viewMode'), 'state.viewMode');
        const scss = fs.readFileSync(path.join(components, 'dashboard/dashboard.scss'), 'utf8');
        assert(scss.includes('.ss_ops_grid.ss_ops_3d2 {'));
        assert(scss.includes('grid-template-areas: "status status" "overview energy"'));
        assert(scss.includes('grid-template-areas: "status" "overview" "energy"'));
        assert(!scss.includes('.ss_ops_grid.ss_ops_3d {'));
    } finally {
        dom.window.close();
    }
});

test('the 3D view switch keeps live readings and suppresses stale flows', async () => {
    const dom = new JSDOM('<main></main>', {
        runScripts: 'outside-only',
        pretendToBeVisual: true,
        url: 'http://localhost',
    });
    const win = dom.window;
    let app;
    try {
        win.eval(fs.readFileSync(path.join(odoo, 'addons/web/static/lib/owl/owl.js'), 'utf8'));
        const renderFrame = win.requestAnimationFrame.bind(win);
        const motion = new win.EventTarget();
        motion.matches = false;
        const sceneFrames = new Map();
        let frameId = 0;
        let time = 0;
        const animateFrame = () => {
            time += 50;
            const callbacks = [...sceneFrames.values()];
            sceneFrames.clear();
            callbacks.forEach(callback => callback(time));
        };
        Object.assign(win, {
            Component: win.owl.Component,
            useState: win.owl.useState,
            useRef: win.owl.useRef,
            useEffect: win.owl.useEffect,
            onMounted: win.owl.onMounted,
            onPatched: win.owl.onPatched,
            onWillUnmount: win.owl.onWillUnmount,
            matchMedia: () => motion,
            requestAnimationFrame: callback => {
                sceneFrames.set(++frameId, callback);
                return frameId;
            },
            cancelAnimationFrame: id => sceneFrames.delete(id),
            registry: { category: () => ({ add() {} }) },
            BmsHistory: class {},
        });
        for (const [file, name] of [
            ['system_overview/system_overview.js', 'SystemOverview'],
            ['dashboard/dashboard.js', 'SmartSolarDashboard'],
        ]) {
            win.eval(fs.readFileSync(path.join(components, file), 'utf8')
                .replace(/^import .*;$/mg, '')
                .replace(`export class ${name}`, `window.${name} = class ${name}`));
        }

        class Fixture extends win.owl.Component {
            static template = 'Fixture';
            static components = { SystemOverview: win.SystemOverview };
            setup() {
                this.state = win.owl.useState({
                    viewMode: '3d',
                    inverterLive: true,
                    chargerLive: true,
                    theme: 'dark',
                    batteries: [{ id: 1, name: 'JK BMS', timestamp: new Date().toISOString(),
                        soc: 85, voltage: 54.836, power: 638, stale_seconds: 10, offline_seconds: 60 }],
                });
            }
        }
        Fixture.prototype.setViewMode = win.SmartSolarDashboard.prototype.setViewMode;
        Fixture.prototype._onOverviewUpdate = win.SmartSolarDashboard.prototype._onOverviewUpdate;
        const dashboard = new win.DOMParser().parseFromString(
            fs.readFileSync(path.join(components, 'dashboard/dashboard.xml'), 'utf8'), 'text/xml'
        );
        const overview = new win.DOMParser().parseFromString(
            fs.readFileSync(path.join(components, 'system_overview/system_overview.xml'), 'utf8'), 'text/xml'
        );
        const viewSwitch = dashboard.querySelector('.ss_view_switch').outerHTML;
        const templates = `<templates>
            <t t-name="Fixture">${viewSwitch}
                <SystemOverview viewMode="state.viewMode" showBms="false" inverterLive="state.inverterLive" chargerLive="state.chargerLive"
                    batteries="state.batteries" theme="state.theme"
                    onUpdate.bind="_onOverviewUpdate"/>
            </t>
            ${overview.documentElement.innerHTML}
        </templates>`;
        app = new win.owl.App(Fixture, {
            templates,
            translateFn: text => text === 'Pin' ? 'Ghim' : text,
        });
        const fixture = await app.mount(win.document.querySelector('main'));
        const query = selector => win.document.querySelector(selector);
        const tick = () => new Promise(resolve => renderFrame(() => renderFrame(resolve)));
        const card = fixture._overviewComponent;

        assert(!query('.ss_view_switch button[data-view-mode="2d"]'));
        assert.equal(query('.ss_view_switch button[data-view-mode="3d"]').getAttribute('aria-pressed'), 'true');
        assert(query('.ss_3d_scene img'));
        assert(!query('.ss_overview_diagram'));
        card.updateFromRealtime({ device_type: 'charge_power', pv_input_power: 600, pv_voltage: 76.4, bat_voltage: 50, bat_current: 10 });
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 200, limiter_power: 13, ac_voltage: 228.6 });
        await tick();
        assert.equal(fixture._overviewComponent, card);
        assert.equal(query('.ss_3d_scene svg').namespaceURI, 'http://www.w3.org/2000/svg');
        assert.equal(win.document.querySelectorAll('.ss_3d_scene .ss_3d_metrics dt').length, 5);
        assert.equal(query('.ss_3d_metrics .ss_3d_solar .ss_3d_voltage').textContent.trim(), '76.4 V');
        assert.equal(query('.ss_3d_metrics .ss_3d_grid .ss_3d_voltage').textContent.trim(), '228.6 V');
        assert.match(query('.ss_3d_scene img').getAttribute('src'), /solar_house\.webp$/);
        assert.equal(query('.ss_3d_scene .ss_3d_soc span').textContent, 'Pin');
        assert.equal(query('.ss_3d_scene .ss_3d_soc strong').textContent, '85%, 54.84 V');
        assert.match(query('.ss_3d_metrics .ss_3d_inverter dd').textContent, /200/);
        assert.match(query('.ss_3d_metrics .ss_3d_home dd').textContent, /213/);
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dt').textContent, 'Sạc pin');
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '638 W');
        const pulse = source => query(`.ss_3d_scene .ss_3d_${source} .ss_3d_pulse`);
        const speed = source => Number(pulse(source).dataset.flowSpeed);
        const offset = source => Number(pulse(source).getAttribute('stroke-dashoffset'));
        const gridSpeed = speed('grid');
        assert(speed('battery') > 0);
        assert(speed('solar') > speed('home'));
        assert(speed('home') > gridSpeed);

        animateFrame();
        let wrapped = false;
        for (let index = 0; index < 15; index++) {
            const before = offset('solar');
            animateFrame();
            const after = offset('solar');
            wrapped ||= after > before;
            const distance = (before - after + 25) % 25;
            assert(Math.abs(distance - speed('solar') * .05) < 1e-6);
        }
        assert(wrapped, 'the dash pattern crossed a complete cycle without a jump');

        const gridPulse = pulse('grid');
        const beforeReverse = offset('grid');
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 800, limiter_power: -13, ac_voltage: 229.2 });
        await tick();
        assert.equal(pulse('grid'), gridPulse);
        assert.equal(offset('grid'), beforeReverse);
        assert.equal(speed('grid'), -gridSpeed);
        assert.equal(query('.ss_3d_metrics .ss_3d_grid .ss_3d_voltage').textContent.trim(), '229.2 V');
        assert(speed('battery') > 0, 'an inverter update must not reverse a charging BMS');
        animateFrame();
        assert(Math.abs(offset('grid') - beforeReverse - gridSpeed * .05) < 1e-6);
        fixture.state.batteries[0].power = -225;
        await tick();
        assert(speed('battery') < 0);
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dt').textContent, 'Xả pin');
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '-225 W');
        const beforeSpeedChange = offset('grid');
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 800, limiter_power: -250 });
        await tick();
        assert(speed('grid') < -gridSpeed);
        assert.equal(offset('grid'), beforeSpeedChange);
        animateFrame();
        assert(Math.abs(offset('grid') - beforeSpeedChange + speed('grid') * .05) < 1e-6);

        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 200, limiter_power: 4, ac_voltage: 230.0 });
        await tick();
        assert(!query('svg .ss_3d_grid'));
        assert.equal(query('.ss_3d_metrics .ss_3d_grid dd').textContent.trim(), '4 W');
        assert.equal(query('.ss_3d_metrics .ss_3d_grid .ss_3d_voltage').textContent.trim(), '230.0 V');
        assert(pulse('home'));
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 200, limiter_power: 10 });
        await tick();
        assert(!query('svg .ss_3d_grid'));
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 200, limiter_power: 10.1 });
        await tick();
        assert(speed('grid') > 0);

        motion.matches = true;
        motion.dispatchEvent(new win.Event('change'));
        assert.equal(sceneFrames.size, 0);
        motion.matches = false;
        motion.dispatchEvent(new win.Event('change'));
        assert.equal(sceneFrames.size, 1);

        fixture.state.theme = 'light';
        fixture.state.chargerLive = false;
        await tick();
        assert(speed('battery') < 0, 'fresh battery power does not depend on MPPT telemetry');
        fixture.state.batteries[0].timestamp = new Date(Date.now() - 15000).toISOString();
        await tick();
        assert.match(query('.ss_3d_scene img').getAttribute('src'), /solar_house_light\.webp$/);
        assert.equal(query('.ss_3d_soc strong').textContent, '—');
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '— W');
        assert(!pulse('battery'));
        assert.match(query('.ss_3d_soc').getAttribute('title'), /Dữ liệu cũ/);

        fixture.state.chargerLive = true;
        await tick();
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dt').textContent, 'Sạc pin · ước tính');
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '300 W');
        assert(speed('battery') > 0);
        assert.equal(query('.ss_3d_soc strong').textContent, '—');

        fixture.state.batteries[0].timestamp = new Date().toISOString();
        fixture.state.batteries[0].power = 0;
        await tick();
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dt').textContent, 'Công suất pin');
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '0 W');
        assert(!pulse('battery'));
        fixture.state.batteries[0].power = -225;
        fixture.state.batteries[0].timestamp = new Date(Date.now() - 15000).toISOString();
        fixture.state.inverterLive = false;
        fixture.state.chargerLive = false;
        await tick();
        assert(!query('.ss_3d_scene .ss_3d_grid .ss_3d_pulse'));
        assert(!query('.ss_3d_scene .ss_3d_battery .ss_3d_pulse'));
        assert.equal(query('.ss_3d_metrics .ss_3d_solar .ss_3d_voltage').textContent.trim(), '— V');
        assert.equal(query('.ss_3d_metrics .ss_3d_grid .ss_3d_voltage').textContent.trim(), '— V');
        assert.match(query('.ss_3d_metrics .ss_3d_grid dd').textContent, /—/);
        fixture.state.batteries[0].timestamp = new Date().toISOString();
        fixture.state.batteries.push({ ...fixture.state.batteries[0], id: 2, name: 'Pin 2', power: 40 });
        await tick();
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '-185 W');
        fixture.state.batteries[1].timestamp = new Date(Date.now() - 15000).toISOString();
        await tick();
        assert.equal(query('.ss_3d_metrics .ss_3d_battery dd').textContent.trim(), '— W');
        query('.ss_view_switch button[data-view-mode="3d2"]').click();
        await tick();
        assert.equal(query('.ss_view_switch button[data-view-mode="3d2"]').getAttribute('aria-pressed'), 'true');
        assert.equal(win.localStorage.getItem('smartsolar_view_mode'), '3d2');
        assert(!query('.ss_overview_diagram'));
        assert.equal(query('.ss_3d_scene svg').getAttribute('viewBox'), '0 0 1344 756');
        assert.match(query('.ss_3d_scene img').getAttribute('src'), /solar_house_3d2\.webp$/);
        assert.equal(query('.ss_3d_scene img').getAttribute('width'), '1344');
        assert.equal(query('.ss_3d_scene img').getAttribute('height'), '756');
        assert.equal(win.document.querySelectorAll('.ss_3d_scene .ss_3d_metrics dt').length, 5);

        query('.ss_view_switch button[data-view-mode="3d"]').click();
        await tick();
        assert.equal(query('.ss_view_switch button[data-view-mode="3d"]').getAttribute('aria-pressed'), 'true');
        assert.equal(win.localStorage.getItem('smartsolar_view_mode'), '3d');
        assert.equal(query('.ss_3d_scene svg').getAttribute('viewBox'), '0 0 1200 800');
        assert.match(query('.ss_3d_scene img').getAttribute('src'), /solar_house_light\.webp$/);
    } finally {
        app?.destroy();
        win.close();
    }
});
