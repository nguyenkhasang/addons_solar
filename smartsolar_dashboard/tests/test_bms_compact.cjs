const {test}=require('node:test');
const {JSDOM}=require('jsdom');
const fs=require('node:fs');
const assert=require('node:assert/strict');
const path=require('node:path');
const root=path.resolve(__dirname,'..');
const odoo=process.env.ODOO_PROJECT_DIR || path.join(root,'../odoo-19.0');

test('3D mới uses compact BMS layout while 3D keeps the existing layout', async () => {
    const dom=new JSDOM('<main id="root"></main>',{runScripts:'outside-only',pretendToBeVisual:true,url:'http://localhost'});
    const w=dom.window;
    try {
        w.eval(fs.readFileSync(path.join(odoo,'addons/web/static/lib/owl/owl.js'),'utf8'));
        Object.assign(w,{Component:w.owl.Component,useState:w.owl.useState,useRef:w.owl.useRef,useEffect:w.owl.useEffect,onWillUnmount:w.owl.onWillUnmount,onMounted:w.owl.onMounted,onPatched:w.owl.onPatched});
        w.eval(fs.readFileSync(path.join(root,'static/src/components/system_overview/system_overview.js'),'utf8').replace(/^import .*;$/mg,'').replace('export class SystemOverview','window.SystemOverview = class SystemOverview'));
        const battery={id:1,name:'Pin test',timestamp:new Date().toISOString(),stale_seconds:10,offline_seconds:60,
            cells:Array(16).fill(3.274),soc:34,voltage:52.376,current:-3.8,power:-199.0288,remaining_capacity:34.5,
            flow_status:'Đang xả',cell_min_index:5,cell_max_index:2,cell_min_voltage:3.272,cell_max_voltage:3.276,
            cell_delta_voltage:.004,battery_temperature_1:34.7,battery_temperature_2:34.3,mos_temperature:34.2};
        const templates=fs.readFileSync(path.join(root,'static/src/components/system_overview/system_overview.xml'),'utf8');
        const mount=async viewMode=>{
            const app=new w.owl.App(w.SystemOverview,{props:{batteries:[battery],theme:'light',showDiagram:false,viewMode},templates});
            const card=await app.mount(w.document.getElementById('root'));
            return {app,card};
        };

        const compact=await mount('3d2');
        assert(w.document.querySelector('.ss_overview_wrap.ss_bms_compact'));
        assert.equal(w.document.querySelectorAll('.ss_bms_compact_metrics .ss_bms_metric').length,4);
        assert.match(w.document.querySelector('.ss_bms_metric_soc').textContent,/34%/);
        assert(w.document.querySelector('.ss_bms_compact_metrics').textContent.includes('52.38 V'));
        assert(w.document.querySelector('.ss_bms_compact_metrics').textContent.includes('-199.0 W'));
        assert(w.document.querySelector('.ss_bms_compact_metrics').textContent.includes('-3.80 A'));
        assert(w.document.querySelector('.ss_bms_compact_facts').textContent.includes('34.50 Ah'));
        assert(w.document.querySelector('.ss_ov_bms_flow_state').classList.contains('discharging'));
        const tick=()=>new Promise(resolve=>w.requestAnimationFrame(()=>w.requestAnimationFrame(resolve)));
        const toggle=w.document.querySelector('.ss_bms_cells_toggle');
        assert.equal(toggle.getAttribute('aria-expanded'),'true');
        assert.equal(w.document.querySelectorAll('.ss_ov_bms_cells > div').length,16);
        assert.equal(w.document.querySelector('.ss_ov_bms_cell_panel .ss_ov_bms_cell_details'),null);
        toggle.click();
        await tick();
        assert.equal(w.document.querySelector('.ss_bms_cells_toggle').getAttribute('aria-expanded'),'false');
        assert.equal(w.document.querySelectorAll('.ss_ov_bms_cells > div').length,0);
        w.document.querySelector('.ss_bms_cells_toggle').click();
        await tick();
        assert.equal(w.document.querySelector('.ss_bms_cells_toggle').getAttribute('aria-expanded'),'true');
        assert.equal(w.document.querySelectorAll('.ss_ov_bms_cells > div').length,16);
        assert(w.document.querySelector('.ss_ov_bms_extremes').textContent.includes('4.0 mV'));
        assert(w.document.querySelector('.ss_ov_bms_temperatures').textContent.includes('Pin T1 34.7 °C'));
        assert(w.document.querySelector('.ss_ov_bms_temperatures').textContent.includes('Pin T2 34.3 °C'));
        assert(w.document.querySelector('.ss_ov_bms_temperatures').textContent.includes('MOS 34.2 °C'));
        assert(!w.document.querySelector('.ss_ov_bms_details'));
        compact.app.destroy();

        const legacy=await mount('3d');
        assert(!w.document.querySelector('.ss_overview_wrap.ss_bms_compact'));
        assert(w.document.querySelector('.ss_ov_bms_details'));
        assert(!w.document.querySelector('.ss_bms_compact_metrics'));
        legacy.app.destroy();
    } finally {
        w.close();
    }
});
