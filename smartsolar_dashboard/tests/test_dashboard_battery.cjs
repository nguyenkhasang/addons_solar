const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = process.argv[2] || path.resolve(__dirname, '..');
const context = {Component: class {}, useState: x=>x, registry:{category:()=>({add(){}})}, console, _t:x=>x};
vm.createContext(context);
for (const [file, name] of [ ['bms_history/bms_history.js','BmsHistory'], ['bms/bms.js','BmsPanel'], ['system_overview/system_overview.js','SystemOverview'], ['dashboard/dashboard.js','SmartSolarDashboard'] ]) {
    const code=fs.readFileSync(path.join(root,'static/src/components',file),'utf8')
        .replace(/^import .*;$/mg,'').replace(`export class ${name}`,`globalThis.${name} = class ${name}`);
    vm.runInContext(code,context);
}
const keys=['labels','gt_output','gt_limiter','gt_pv','gt_charge','gt_observed_at','cp_charge','cp_pv_v','cp_bat_v','cp_pv_input','bat_v','bat_v_min','bat_a','bat_net_a','bat_net_w','eff_pv_in','eff_charge','eff_pct'];
function dashboard() {
    const c=new context.SmartSolarDashboard();
    c.state={timeRange:'1h',theme:'dark',data:{devices:[{type:'charge_power'},{type:'grid_tie_inverter'}]}};
    c._rt={};c._rtBuffer=Object.fromEntries(keys.map(k=>[k,[]]));c._rtBuffer.temp_map={};
    c._RT_MAX=120;c.charts={};c._overviewComponent=null;
    c.refs=Object.fromEntries(['chargePower','gridTie','temperature','battery','pvEfficiency','distribution']
        .map(name=>[name,{el:null}]));
    return c;
}
const charger={device_type:'charge_power',device_guid:'mppt',system_id:1,label:'2026-10-07 09:00:00',pv_input_power:600,charge_power:600,bat_voltage:50,bat_current:10,pv_voltage:100};
const inverter={device_type:'grid_tie_inverter',device_guid:'gti',system_id:1,label:'2026-10-07 09:00:01',output_power:200,limiter_power:5};
let count=0;
function test(name, action){action();count++;process.stdout.write('PASS '+name+'\n');}
test('widget net watts/current do not repeat PV or MPPT current',()=>{
    const c=dashboard();c._appendRealtimePoint(charger);c._appendRealtimePoint(inverter);
    assert.equal(c.realtimeChargeW,300);assert.equal(c.realtimeBatA,6);assert.equal(c.realtimeMpptA,10);
    assert.equal(c.realtimeBatteryFlow.gross,500);assert(c.realtimeBatStatus.includes('Sạc'));
    assert.equal(c._rtBuffer.eff_pct.at(-1),500/600*100);
});
test('positive MPPT current cannot hide net battery discharge',()=>{
    const c=dashboard();c._appendRealtimePoint(charger);c._appendRealtimePoint({...inverter,output_power:650});
    assert.equal(c.realtimeChargeW,-150);assert.equal(c.realtimeBatA,-3);assert(c.realtimeBatStatus.includes('Xả'));
});
test('missing counterpart remains unknown',()=>{
    const c=dashboard();c._appendRealtimePoint(charger);assert.equal(c.realtimeChargeW,null);assert.equal(c.realtimeBatA,null);
});
test('stale counterpart is not displayed as a measurement',()=>{
    const c=dashboard();c._appendRealtimePoint(charger);c._appendRealtimePoint({...inverter,label:'2026-10-07 09:02:00'});
    assert.equal(c.realtimeChargeW,null);assert(c.realtimeBatStatus.includes('Thiếu'));
});
test('different systems never form a battery balance',()=>{
    const c=dashboard();c._appendRealtimePoint(charger);c._appendRealtimePoint({...inverter,system_id:2});assert.equal(c.realtimeChargeW,null);
});
test('unsupported multiple-device live scope remains unknown',()=>{
    const c=dashboard();c.state.data.devices.push({type:'charge_power'});c._appendRealtimePoint(charger);c._appendRealtimePoint(inverter);
    assert.equal(c.realtimeChargeW,null);
});
test('all live power/current buffers remain aligned and bounded',()=>{
    const c=dashboard();for(let i=0;i<130;i++){c._appendRealtimePoint(charger);c._appendRealtimePoint(inverter);}
    for(const key of keys) assert.equal(c._rtBuffer[key].length,120,key);
});
test('historical alignment preserves missing and signed values',()=>{
    const c=dashboard();c.state.data.battery_flow={labels:['a','c'],net_power:[-138,500],net_current:[-2.5,9]};
    assert.deepEqual(Array.from(c._alignBatteryFlow(['a','b','c'],'net_power')),[-138,null,500]);
});
test('append updates exactly one label and point per dataset',()=>{
    const c=dashboard();c._fmtLabel=x=>x;
    c._appendRealtimePoint(charger);c._appendRealtimePoint(inverter);
    c.state.timeRange='realtime';
    for(const [name,n] of Object.entries({gridTie:4,chargePower:2,battery:2,pvEfficiency:3})) c.charts[name]={data:{labels:[],datasets:Array.from({length:n},()=>({data:[]}))},update(){}};
    c._appendRealtimePoint(charger);c._appendRealtimePoint(inverter);
    for(const chart of Object.values(c.charts)){assert.equal(chart.data.labels.length,2);for(const ds of chart.data.datasets)assert.equal(ds.data.length,2);}
    assert.equal(c.charts.battery.data.datasets[0].data.at(-1),50);assert.equal(c.charts.battery.data.datasets[1].data.at(-1),6);
    assert.equal(c.charts.gridTie.data.datasets[3].data.at(-1),300);
});
test('first Live frame builds the chart without sharing its arrays with the buffer',()=>{
    const c=dashboard();c.state.timeRange='realtime';c._fmtLabel=x=>x;
    c.refs.chargePower={el:{getContext:()=>({createLinearGradient:()=>({addColorStop(){}})})}};
    for(const name of ['GridTie','Temperature','Battery','PvEfficiency','Distribution']) c[`_render${name}Chart`]=()=>{};
    context.Chart=class {constructor(ctx,options){this.data=options.data;} update(){}};
    c._appendRealtimePoint(charger);
    assert.equal(c.charts.chargePower.data.labels.length,1);
    assert.notEqual(c.charts.chargePower.data.datasets[0].data,c._rtBuffer.cp_charge);
    c._appendRealtimePoint({...charger,label:'2026-10-07 09:00:02',pv_input_power:650});
    assert.equal(c.charts.chargePower.data.labels.length,2);
    assert.deepEqual(Array.from(c.charts.chargePower.data.datasets[0].data),[600,650]);
    assert.deepEqual(Array.from(c._rtBuffer.cp_charge),[600,650]);
});
test('battery chart shows only voltage and signed net current',()=>{
    const c=dashboard();c.state.data.battery={labels:['a','b'],bat_voltage:[50,50],bat_voltage_min:[50,50],bat_current:[10,10]};
    c.state.data.battery_flow={labels:['a','b'],net_current:[6,-2],net_power:[300,-100]};
    c.refs={battery:{el:{getContext:()=>({createLinearGradient:()=>({addColorStop(){}})})}}};
    context.Chart=class {constructor(ctx,opts){this.data=opts.data;}};
    c._fmtLabel=x=>x;c._renderBatteryChart();
    assert.equal(c.charts.battery.data.datasets.length,2);
    assert(c.charts.battery.data.datasets[0].label.includes('Điện áp pin'));
    assert.equal(c.charts.battery.data.datasets[0].yAxisID,'y');
    assert.equal(c.charts.battery.data.datasets[1].yAxisID,'y1');
    assert(c.charts.battery.data.datasets[1].label.includes('sạc/xả'));
    assert(c.charts.battery.data.datasets[1].pointRadius > 0);
    assert.deepEqual(Array.from(c.charts.battery.data.datasets[1].data),[6,-2]);
    c.state.data.battery_flow.net_current=[null,0];c._renderBatteryChart();
    assert.deepEqual(Array.from(c.charts.battery.data.datasets[1].data),[null,0]);
});
test('second-bucket Live history aligns already paired MPPT and AC labels',()=>{
    const c=dashboard();c.state.data.battery_flow={bucket:'second', labels:['2026-10-07 09:00:00'],net_power:[-138]};
    assert.deepEqual(Array.from(c._alignBatteryFlow(['2026-10-07 09:00:01','2026-10-07 09:00:30'],'net_power')),[-138,null]);
});
test('Live pie uses live inverter samples instead of old counter distribution',()=>{
    const c=dashboard();c.state.timeRange='realtime';c._fmtLabel=x=>x;
    c.state.data.distribution={available:true,data:[0,100],estimated:false};
    c._appendRealtimePoint(inverter);
    c._appendRealtimePoint({...charger,label:'2026-10-07 09:01:00'});
    c._appendRealtimePoint({...inverter,label:'2026-10-07 09:01:01'});
    assert.equal(c.distributionInfo.estimated,true);
    assert(Math.abs(c.distributionInfo.data[0]-200/60000)<1e-12);
    assert(Math.abs(c.distributionInfo.percentages[0]-200/205*100)<1e-8);
    assert(c.distributionSubtitle.includes('trực tiếp'));
});
test('Live pie does not integrate repeated cached power over an outage',()=>{
    const c=dashboard();c.state.timeRange='realtime';c._fmtLabel=x=>x;
    c._appendRealtimePoint(inverter);
    c._appendRealtimePoint({...charger,label:'2026-10-07 09:10:00'});
    assert.equal(c.distributionInfo.available,false);
    c._appendRealtimePoint({...inverter,label:'2026-10-07 09:10:01'});
    assert.equal(c.distributionInfo.available,false);
});
test('Live pie reuses its chart, disables animation and skips unchanged readings',()=>{
    const c=dashboard();c.state.timeRange='realtime';c.refs.distribution.el={getContext:()=>({})};
    let snapshot={labels:['Inverter','Grid'],data:[0.2,0.01],available:true};
    c._liveDistributionFromBuffer=()=>snapshot;
    let created=0,destroyed=0;const updates=[];
    context.Chart=class {constructor(ctx,config){created++;this.data=config.data;this.options=config.options;}
        destroy(){destroyed++;}update(mode){updates.push(mode);}};
    c._renderDistributionChart();const chart=c.charts.distribution;
    assert.equal(chart.options.animation,false);
    c._renderDistributionChart();assert.equal(updates.length,0);
    snapshot={...snapshot,data:[0.21,0.012]};c._renderDistributionChart();
    assert.equal(c.charts.distribution,chart);assert.equal(created,1);assert.equal(destroyed,0);
    assert.deepEqual(updates,['none']);
    const label=chart.options.plugins.tooltip.callbacks.label({parsed:0.012,label:'Grid',dataset:chart.data.datasets[0],dataIndex:1});
    assert(label.includes('5.4%'));
});
(async()=>{
    const c=dashboard();c.state.timeRange='realtime';c.notification={add(){}};
    const requests=[];c._renderAllCharts=()=>{};
    context.rpc=async(route,args)=>{requests.push({route,args});return {...c.state.data,kpi:{},cutoff:'2026-10-15 01:00:00'};};
    await c._loadData();assert.equal(requests[0].route,'/smartsolar/dashboard/overview');
    await c._loadCharts();assert.equal(requests[1].args.time_range,'2min');
    assert.equal(requests[1].args.include_overview,false);assert.equal(requests[1].args.end_at,'2026-10-15 01:00:00');count++;
    process.stdout.write('PASS changing system while Live requests two-minute history\n');
    process.stdout.write(`${count} dashboard battery cases passed\n`);
})().catch(error=>{console.error(error);process.exitCode=1;});

test('daily peaks show precise times, separate metrics, zero and missing data',()=>{
    const c=dashboard();
    c.state.data.kpi={pv_peak:{time:'12:47:23',power_w:1500.4},load_peak:{time:'18:02:09',power_w:1650}};
    assert.equal(c.pvPeakPowerLabel,'12:47:23 (1500 W)');
    assert.equal(c.loadPeakPowerLabel,'18:02:09 (1650 W)');
    c.state.data.kpi.pv_peak={time:'00:00:00',power_w:0};
    assert.equal(c.pvPeakPowerLabel,'00:00:00 (0 W)');
    c.state.data.kpi.load_peak={time:null,power_w:null};
    assert.equal(c.loadPeakPowerLabel,'—');
    c.state.data.kpi={};
    assert.equal(c.pvPeakPowerLabel,'—');
});

test('daily consumption stacks two branches and overlays PV independently',()=>{
    const c=dashboard();
    c.refs.energy={el:{getContext:()=>({clearRect(){}})}};
    c.energyChartData={labels:['2026-10-07','2026-10-08'],
        inverter_kwh:[1.8,0],grid_kwh:[0.03,0],total_kwh:[1.83,0],pv_kwh:[2.5,null],estimated:[true,false],coverage_pct:[75,100]};
    let config;
    context.Chart=class {constructor(ctx,options){config=options;} destroy(){}};
    c._renderEnergyChart();
    assert.equal(config.type,'bar');
    assert.equal(config.data.datasets.length,3);
    assert.equal(config.data.datasets[0].stack,config.data.datasets[1].stack);
    assert.deepEqual(config.data.datasets[0].data,[1.8,0]);
    assert.deepEqual(config.data.datasets[1].data,[0.03,0]);
    assert.equal(config.data.datasets[0].backgroundColor,'#1E88E5');
    assert.equal(config.data.datasets[1].backgroundColor,'#EF4444');
    assert.equal(config.data.datasets[2].borderColor,'#FFB800');
    assert.equal(config.data.datasets[2].type,'line');
    assert.equal(config.data.datasets[2].stack,'pv');
    assert.notEqual(config.data.datasets[2].stack,config.data.datasets[0].stack);
    assert.deepEqual(config.data.datasets[2].data,[2.5,null]);
    assert.equal(config.data.datasets[2].spanGaps,false);
    assert.equal(config.data.datasets[2].fill,false);

    assert(config.options.scales.x.stacked && config.options.scales.y.stacked);
    const tooltip=config.options.plugins.tooltip.callbacks.footer;
    assert.deepEqual(Array.from(tooltip([{dataIndex:0}])),[`Tổng tiêu thụ: ${c.fmtNumber(1.83,3)} kWh`]);
    assert.deepEqual(Array.from(tooltip([{dataIndex:1}])),[`Tổng tiêu thụ: ${c.fmtNumber(0,3)} kWh`]);
    c.energyChartData.total_kwh[1]=null;
    assert.deepEqual(Array.from(tooltip([{dataIndex:1}])),['Tổng tiêu thụ: chưa có dữ liệu']);
    assert.equal(tooltip([]),'');
    delete c.energyChartData.pv_kwh;
    c._renderEnergyChart();
    assert.deepEqual(Array.from(config.data.datasets[2].data),[null,null]);
});

test('PV and MPPT chart shows only PV power and PV voltage',()=>{
    const c=dashboard();
    c.state.data.charge_power={labels:['a','b'],avg_power:[600,0],pv_voltage:[100,0],bat_voltage:[50,51]};
    c.refs.chargePower={el:{getContext:()=>({createLinearGradient:()=>({addColorStop(){}})})}};
    let config;
    context.Chart=class {constructor(ctx,opts){config=opts;}};
    c._fmtLabel=x=>x;c._renderChargePowerChart();
    assert.equal(config.data.datasets.length,2);
    assert.equal(config.data.datasets[0].label,'Công suất PV vào (W)');
    assert.equal(config.data.datasets[1].label,'Điện áp PV (V)');
    assert.deepEqual(Array.from(config.data.datasets[0].data),[600,0]);
    assert.deepEqual(Array.from(config.data.datasets[1].data),[100,0]);
    assert.equal(config.data.datasets[0].yAxisID,'y');
    assert.equal(config.data.datasets[1].yAxisID,'y1');
});

test('chart update status distinguishes historical polling from live connection',()=>{
    const c=dashboard();
    c.state.autoRefresh=true;c.state.realtimeActive=true;
    assert.equal(c.chartUpdateLabel,'Tự cập nhật');
    c.state.autoRefresh=false;
    assert.equal(c.chartUpdateLabel,'Đã tạm dừng tự cập nhật');
    c.state.timeRange='realtime';
    assert.equal(c.chartUpdateLabel,'Đang chờ dữ liệu');
    c.state.data.kpi={total_devices:2,online_devices:2,offline_devices:0};
    assert.equal(c.chartUpdateLabel,'Đang nhận dữ liệu');
    c.state.data.kpi={total_devices:2,online_devices:1,offline_devices:1};
    assert.equal(c.chartUpdateLabel,'Một phần mất kết nối');
    c.state.data.kpi={total_devices:2,online_devices:0,offline_devices:2};
    assert.equal(c.chartUpdateLabel,'Mất kết nối');
});

test('heatmap starts coloring at 5 W across metrics and themes without changing readings',()=>{
    context.window={devicePixelRatio:1};
    for(const theme of ['dark','light']) {
        for(const metric of ['grid_out','pv_input','total_load']) {
            const c=dashboard();
            c.state.theme=theme;c.state.heatmapMetric=metric;
            const values=[[null,0,0.1,4.99,5,5.1,500]];
            c._heatmapData={days:['2026-11-13'],hours:Array.from({length:24},(_,i)=>i),
                series:{[metric]:{values,max_val:500}}};
            const fills=[],labels=[];
            const ctx={scale(){},clearRect(){},fillRect(){fills.push(this.fillStyle);},
                fillText(text){labels.push(text);}};
            c.refs.heatmap={el:{parentElement:{getBoundingClientRect:()=>({width:800,height:360})},
                style:{},getContext:()=>ctx}};
            c._renderHeatmapChart();
            const neutral=theme==='dark'?'rgba(30,42,60,0.5)':'rgba(226,232,240,0.5)';
            const cells=fills.slice(1,8);
            assert.deepEqual(cells.slice(0,4),Array(4).fill(neutral));
            for(const color of cells.slice(4)) assert.notEqual(color,neutral);
            assert(labels.includes('5W'));
            assert.equal(c._heatmapLayout.values[0][2],0.1);
            assert.equal(c._heatmapLayout.values[0][3],4.99);
        }
    }
});

test('house load stacks inverter and grid power with independent PV and battery overlays',()=>{
    const c=dashboard();
    c.state.data.grid_tie={labels:['a','b','c','d'],output_power:[300,0,null,200],limiter_power:[50,0,20,null]};
    c.state.data.charge_power={labels:['a','b','c','d'],pv_input_power:[600,0,100,100]};
    c.state.data.battery_flow={labels:['a','b','c','d'],net_power:[-200,0,100,50]};
    c.refs.gridTie={el:{getContext:()=>({createLinearGradient:()=>({addColorStop(){}})})}};
    c._fmtLabel=value=>value;
    context.Chart=class {
        constructor(ctx,config){this.data=config.data;this.options=config.options;}
        update(){}
    };
    c._renderGridTieChart();
    const chart=c.charts.gridTie;
    const [output,grid,pv,battery]=chart.data.datasets;
    assert.equal(output.stack,grid.stack);
    assert.notEqual(pv.stack,output.stack);
    assert.notEqual(battery.stack,output.stack);
    assert.notEqual(pv.stack,battery.stack);
    assert.equal(output.fill,'origin');
    assert.equal(grid.fill,'-1');
    assert.equal(pv.fill,false);
    assert.equal(battery.fill,false);
    assert(output.order>pv.order && grid.order>battery.order);
    assert.equal(chart.options.scales.y.stacked,true);
    assert.deepEqual(Array.from(battery.data),[-200,0,100,50]);
    const total=index=>chart.options.plugins.tooltip.callbacks.footer([{chart,dataIndex:index}]);
    assert.equal(total(0),`Tổng tải: ${c.fmtNumber(350,0)} W`);
    assert.equal(total(1),`Tổng tải: ${c.fmtNumber(0,0)} W`);
    assert.equal(total(2),'Tổng tải: chưa đủ dữ liệu');
    assert.equal(total(3),'Tổng tải: chưa đủ dữ liệu');
    assert.equal(chart.options.plugins.tooltip.callbacks.footer([]),'');
    c._renderDistributionChart=()=>{};
    c._appendRealtimePoint(inverter);
    c.state.timeRange='realtime';
    c._appendRealtimePoint({...inverter,output_power:400,limiter_power:75});
    assert.equal(total(4),`Tổng tải: ${c.fmtNumber(475,0)} W`);
    assert.equal(chart.data.datasets.length,4);
    assert.equal(output.stack,grid.stack);
});


test('hourly energy labels keep the full day and live refresh reuses the chart',()=>{
    const c=dashboard();
    c.refs.energy={el:{getContext:()=>({})}};
    c.state.energyRange='day';
    const labels=Array.from({length:24},(_,hour)=>`${String(hour).padStart(2,'0')}:00`);
    c.energyChartData={labels,inverter_kwh:[0.6,0.3,...Array(22).fill(null)],
        grid_kwh:[0.06,0.03,...Array(22).fill(null)],total_kwh:[0.66,0.33,...Array(22).fill(null)],
        pv_kwh:[0.9,0.45,...Array(22).fill(null)]};
    let created=0;
    context.Chart=class {
        constructor(ctx,config){this.data=config.data;this.options=config.options;this.updated=0;created++;}
        update(mode){assert.equal(mode,'none');this.updated++;}
    };
    c._renderEnergyChart();
    const chart=c.charts.energy;
    assert.equal(chart.data.labels[0],'00:00');
    assert.equal(chart.data.labels[23],'23:00');
    assert.equal(chart.data.labels.length,24);
    assert.equal(chart.options.scales.x.ticks.maxTicksLimit,24);
    assert.equal(chart.data.datasets[0].data[2],null);
    c.energyChartData.inverter_kwh[1]=0.4;
    c._renderEnergyChart();
    assert.equal(c.charts.energy,chart);
    assert.equal(created,1);
    assert.equal(chart.updated,1);
    assert.equal(chart.data.datasets[0].data[1],400);
});

test('energy chart uses Wh for intraday ranges and kWh for longer ranges', () => {
    const c = dashboard();
    c.refs.energy = {el: {getContext: () => ({})}};
    c.energyChartData = {
        labels: ['first', 'second'],
        inverter_kwh: [0.0125, 0],
        grid_kwh: [0.001, 0],
        total_kwh: [0.0135, 0],
        pv_kwh: [0.015, null],
    };
    context.Chart = class {
        constructor(ctx, config) {
            this.data = config.data;
            this.options = config.options;
        }
        update() {}
    };
    const ranges = [
        ['realtime', 'Wh'], ['1h', 'Wh'], ['6h', 'Wh'], ['12h', 'Wh'],
        ['day', 'Wh'], ['yesterday', 'Wh'],
        ['1week', 'kWh'], ['1month', 'kWh'], ['1year', 'kWh'],
    ];
    for (const [range, unit] of ranges) {
        c.state.energyRange = range;
        c._renderEnergyChart();
        const {data, options} = c.charts.energy;
        const scale = unit === 'Wh' ? 1000 : 1;
        assert.equal(options.scales.y.title.text, `Điện năng (${unit})`);
        assert(data.datasets.every(dataset => dataset.label.endsWith(`(${unit})`)));
        assert.equal(data.datasets[0].data[0], 0.0125 * scale);
        assert.equal(data.datasets[1].data[0], 0.001 * scale);
        assert.equal(data.datasets[2].data[0], 0.015 * scale);
        assert.equal(data.datasets[1].data[1], 0);
        assert.equal(data.datasets[2].data[1], null);
        const footer = options.plugins.tooltip.callbacks.footer;
        assert.equal(footer([{dataIndex: 0}])[0],
            `Tổng tiêu thụ: ${c.fmtNumber(0.0135 * scale, 3)} ${unit}`);
    }
    assert.deepEqual(c.energyChartData.inverter_kwh, [0.0125, 0]);
});
