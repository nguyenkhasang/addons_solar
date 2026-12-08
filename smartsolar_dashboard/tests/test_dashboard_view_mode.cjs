const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { JSDOM } = require('jsdom');

const root = path.resolve(__dirname, '../..');
const components = path.join(root, 'smartsolar_dashboard/static/src/components');
const odoo = process.env.ODOO_PROJECT_DIR || path.join(root, '../odoo-19.0');

test('the 2D/3D switch keeps live readings and suppresses stale flows', async () => {
    const dom = new JSDOM('<main></main>', {
        runScripts: 'outside-only',
        pretendToBeVisual: true,
        url: 'http://localhost',
    });
    const win = dom.window;
    let app;
    try {
        win.eval(fs.readFileSync(path.join(odoo, 'addons/web/static/lib/owl/owl.js'), 'utf8'));
        Object.assign(win, {
            Component: win.owl.Component,
            useState: win.owl.useState,
            onMounted: win.owl.onMounted,
            onWillUnmount: win.owl.onWillUnmount,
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
                    viewMode: '2d',
                    inverterLive: true,
                    theme: 'dark',
                    batteries: [{ id: 1, name: 'JK BMS', timestamp: new Date().toISOString(),
                        soc: 37, stale_seconds: 10, offline_seconds: 60 }],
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
                <SystemOverview viewMode="state.viewMode" showBms="false" inverterLive="state.inverterLive"
                    batteries="state.batteries" theme="state.theme"
                    onUpdate.bind="_onOverviewUpdate"/>
            </t>
            ${overview.documentElement.innerHTML}
        </templates>`;
        app = new win.owl.App(Fixture, { templates });
        const fixture = await app.mount(win.document.querySelector('main'));
        const query = selector => win.document.querySelector(selector);
        const tick = () => new Promise(resolve => win.requestAnimationFrame(() => win.requestAnimationFrame(resolve)));
        const card = fixture._overviewComponent;

        assert(query('.ss_overview_diagram'));
        assert(!query('.ss_3d_scene img'));
        card.updateFromRealtime({ device_type: 'charge_power', pv_input_power: 600, bat_voltage: 50, bat_current: 10 });
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 200, limiter_power: 13 });
        query('.ss_view_switch button:last-child').click();
        await tick();
        assert.equal(query('.ss_view_switch button:last-child').getAttribute('aria-pressed'), 'true');
        assert.equal(win.localStorage.getItem('smartsolar_view_mode'), '3d');
        assert.equal(fixture._overviewComponent, card);
        assert(!query('.ss_overview_diagram'));
        assert.equal(query('.ss_3d_scene svg').namespaceURI, 'http://www.w3.org/2000/svg');
        assert.equal(win.document.querySelectorAll('.ss_3d_scene .ss_3d_metrics dd:not(.ss_3d_soc)').length, 5);
        assert.match(query('.ss_3d_scene img').getAttribute('src'), /solar_house\.webp$/);
        assert.match(query('.ss_3d_scene .ss_3d_soc').textContent, /37%/);
        assert.match(query('.ss_3d_metrics .ss_3d_inverter dd').textContent, /200/);
        assert.match(query('.ss_3d_metrics .ss_3d_home dd').textContent, /213/);
        assert.match(query('.ss_3d_metrics .ss_3d_battery dt').textContent, /Sạc pin/);
        assert(query('.ss_3d_scene .ss_3d_battery .ss_3d_pulse:not(.reverse)'));
        const duration = source => parseFloat(
            query(`.ss_3d_scene .ss_3d_${source} .ss_3d_pulse`).style.getPropertyValue('--ss-3d-duration')
        );
        const gridDuration = duration('grid');
        assert(duration('solar') < duration('home'));
        assert(duration('home') < gridDuration);

        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 800, limiter_power: -13 });
        await tick();
        assert(query('.ss_3d_scene .ss_3d_grid .ss_3d_pulse.reverse'));
        assert(query('.ss_3d_scene .ss_3d_battery .ss_3d_pulse.reverse'));
        assert.equal(duration('grid'), gridDuration);
        assert.match(query('.ss_3d_metrics .ss_3d_battery dt').textContent, /Xả pin/);
        card.updateFromRealtime({ device_type: 'grid_tie_inverter', output_power: 800, limiter_power: -250 });
        await tick();
        assert(duration('grid') < gridDuration);

        fixture.state.theme = 'light';
        fixture.state.batteries[0].timestamp = new Date(Date.now() - 15000).toISOString();
        await tick();
        assert.match(query('.ss_3d_scene img').getAttribute('src'), /solar_house_light\.webp$/);
        assert.match(query('.ss_3d_soc').textContent, /—/);
        assert.match(query('.ss_3d_soc').getAttribute('title'), /Dữ liệu cũ/);

        fixture.state.inverterLive = false;
        await tick();
        assert(!query('.ss_3d_scene .ss_3d_grid .ss_3d_pulse'));
        assert(!query('.ss_3d_scene .ss_3d_battery .ss_3d_pulse'));
        assert.match(query('.ss_3d_metrics .ss_3d_grid dd').textContent, /—/);
        query('.ss_view_switch button:first-child').click();
        await tick();
        assert(query('.ss_overview_diagram'));
        assert(!query('.ss_3d_scene img'));
        assert.equal(win.localStorage.getItem('smartsolar_view_mode'), '2d');
    } finally {
        app?.destroy();
        win.close();
    }
});
