const {JSDOM}=require('jsdom');
const fs=require('node:fs'),assert=require('node:assert/strict'),path=require('node:path');
const root=path.resolve(__dirname,'../..');
const dom=new JSDOM('<main id="root"></main>',{runScripts:'outside-only',pretendToBeVisual:true});
const w=dom.window;
w.eval(fs.readFileSync(path.join(process.env.ODOO_PROJECT_DIR || path.join(root, '../odoo-19.0'), 'addons/web/static/lib/owl/owl.js'),'utf8'));
Object.assign(w,{Component:w.owl.Component,useState:w.owl.useState,SystemOverview:class{},BmsHistory:class{},
    registry:{category:()=>({add(){}})},_t:x=>x});
w.eval(fs.readFileSync(root+'/smartsolar_dashboard/static/src/components/dashboard/dashboard.js','utf8')
    .replace(/^import .*;$/mg,'').replace('export class SmartSolarDashboard','window.Dashboard = class SmartSolarDashboard')
    .replace('registry.category("actions").add("smartsolar_dashboard", SmartSolarDashboard);',''));
let clicked;
const data={devices:[{id:1,guid:'mppt',system_id:1,type:'charge_power',name:'MPPT',system_name:'Solar',power:10,temperature:30,status:'offline',is_online:false,last_sync:'2026-10-14 12:00:00'},
    {id:2,guid:'gti',system_id:1,type:'grid_tie_inverter',name:'GTI',system_name:'Solar',power:20,temperature:31,status:'offline',is_online:false,last_sync:'2026-10-14 12:00:00'}],kpi:{temperature_alert:45}};
class DeviceRows extends w.owl.Component {
    static template='DeviceRows';
    setup(){this.state=w.owl.useState({systemId:1,data});this._deviceRealtime=new Map();this.action={doAction:a=>{clicked=a.res_id;}};}
}
for(const name of ['_updateDeviceFromRealtime','_updateBmsFromRealtime','_refreshDeviceHealth','_refreshBmsConnection','deviceDotClass',
    'deviceSyncLabel','deviceSyncDetails','fmtNumber','deviceTypeLabel','onDeviceClick','bmsSyncLabel','bmsConnectionLabel','bmsDotClass'])
    DeviceRows.prototype[name]=w.Dashboard.prototype[name];
for(const name of ['connectionBatteries','connectionTotals','onlinePercent','offlineDeviceNames','connectionState'])
    Object.defineProperty(DeviceRows.prototype, name, Object.getOwnPropertyDescriptor(w.Dashboard.prototype, name));
const xml=fs.readFileSync(root+'/smartsolar_dashboard/static/src/components/dashboard/dashboard.xml','utf8');
const document = new w.DOMParser().parseFromString(xml, 'text/xml');
const panel = new w.XMLSerializer().serializeToString(document.querySelector('.ss_device_panel'));
const tick=async()=>{await new Promise(r=>w.requestAnimationFrame(()=>w.requestAnimationFrame(r)));};
(async()=>{
    const app=new w.owl.App(DeviceRows,{templates:'<templates><t t-name="DeviceRows">'+panel+'</t></templates>'});
    const card=await app.mount(w.document.getElementById('root'));await tick();
    const rows=()=>w.document.querySelectorAll('.ss_device_row');assert.equal(rows().length,2);
    card._updateDeviceFromRealtime({device_id:1,device_guid:'mppt',system_id:1,device_type:'charge_power',pv_input_power:600,temperature:50,label:'2026-10-14 12:00:01'});
    await tick();assert(rows()[0].textContent.includes('600'));assert(rows()[0].textContent.includes('12:00:01'));
    assert(rows()[0].classList.contains('status_warning'));assert(rows()[0].querySelector('.alert'));
    card._updateDeviceFromRealtime({device_id:2,device_guid:'gti',system_id:1,device_type:'grid_tie_inverter',output_power:0,temperature:0,label:'2026-10-14 12:00:02'});
    await tick();assert(rows()[1].textContent.includes('12:00:02'));assert(rows()[1].classList.contains('status_online'));
    assert.equal(card.state.data.devices[1].power,0);
    rows()[1].click();assert.equal(clicked,2);assert.equal(rows().length,2);
    const seen = Date.parse('2026-10-14T05:00:02Z');
    card.state.data.bms = [
        {id:1,system_id:1,name:'Pin JK',soc:0,status:'online',last_seen:new Date(seen).toISOString(),stale_seconds:10,offline_seconds:60},
        {id:2,system_id:2,name:'Pin khác',status:'online'},
    ];
    await tick();
    assert.equal(rows().length,3);
    assert(rows()[2].textContent.includes('Pin JK'));
    assert(rows()[2].textContent.includes('0%'));
    assert(rows()[2].textContent.includes('12:00:02'));
    assert.equal(card.connectionTotals.online,3);
    assert.equal(card.onlinePercent,100);
    card._refreshDeviceHealth(seen + 10_000);
    await tick();
    assert(rows()[2].classList.contains('status_stale'));
    assert.equal(card.connectionTotals.stale,1);
    card._refreshDeviceHealth(seen + 60_001);
    await tick();
    assert(rows()[2].classList.contains('status_offline'));
    assert(card.offlineDeviceNames.includes('Pin JK'));
    const dot = () => rows()[2].querySelector('.ss_device_dot');
    assert(!dot().classList.contains('pulse-a'));
    const resumed = {...card.state.data.bms[0],status:'online',last_seen:new Date(seen + 60_002).toISOString()};
    card._updateBmsFromRealtime(resumed);
    await tick();
    assert(rows()[2].classList.contains('status_online'));
    assert(dot().classList.contains('pulse-a'));
    card._updateBmsFromRealtime(resumed);
    await tick();
    assert(dot().classList.contains('pulse-a'));
    card._updateBmsFromRealtime({...resumed,last_seen:new Date(seen + 61_002).toISOString()});
    await tick();
    assert(dot().classList.contains('pulse-b'));
    assert(!dot().classList.contains('pulse-a'));
    assert(!rows()[0].querySelector('.ss_device_dot').classList.contains('pulse-b'));
    app.destroy();dom.window.close();console.log('PASS Owl device rows: reactive bus values, zero, warning, time, compact markup and device click');
})().catch(e=>{console.error(e);dom.window.close();process.exit(1);});
