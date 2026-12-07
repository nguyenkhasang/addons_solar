# -*- coding: utf-8 -*-
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from odoo.addons.smartsolar.services.raw_windows import RawWindowSampler

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install', 'smartsolar_dashboard')
class TestEnergyDistribution(TransactionCase):

    def test_window_energy_and_peak_use_incoming_frames(self):
        system, _now = self._distribution_fixture([])
        device = self.env['smartsolar.device'].search([('system_id', '=', system.id)])
        start = datetime(2026, 10, 10, 4)
        end = start + timedelta(seconds=20)
        epoch = start.replace(tzinfo=timezone.utc).timestamp()
        sampler = RawWindowSampler()
        sampler.configure(20, 0)
        for second in range(21):
            sampler.add(device.device_guid, {
                'topic': 'grid_tie_inverter', 'deviceId': device.device_guid,
                '_received_at': epoch + second,
                'payload': {'output_power': 1000 if 4 <= second < 6 else 0,
                            'limiter_power': 180, 'energy_total': 4 + second / 1000,
                            'limiter_total': 8},
            }, 'grid_tie_inverter')
        frame, window = sampler.peek(device.device_guid)
        self.assertTrue(device._save_mqsolar_raw_sample(frame, window))
        self.assertFalse(device._save_mqsolar_raw_sample(frame, window))
        raw = self.env['grid.tie.inverter'].search([('device_id', '=', device.id)])
        self.assertEqual(raw.output_power, 100)
        self.assertAlmostEqual(raw.energy_total, 4.019)
        self.assertEqual(raw.sample_window['sample_count'], 20)
        dashboard = self.env['smartsolar.dashboard']
        self.env.flush_all()
        estimate = dashboard._distribution_power_estimate(start, end, system.id)
        self.assertEqual(estimate['data'], [0.000556, 0.001])
        self.assertEqual(estimate['coverage_pct'], 100)
        with patch.object(fields.Datetime, 'now', return_value=start + timedelta(hours=1)):
            self.env['grid.tie.inverter.summary']._aggregate_hourly(1)
        summary = self.env['grid.tie.inverter.summary'].search([('device_id', '=', device.id)])
        self.assertEqual(summary.output_power_max, 1000)
        self.assertEqual(summary.metric_extrema['output_power']['max']['observed_at'], '2026-10-10T04:00:04')
        self.assertEqual(summary.metric_statistics['output_power']['count'], 20)
        self.assertAlmostEqual(summary.power_energy['output_power']['value'], 2000 / 3600000)

    def test_distribution_uses_selected_range_delta_and_percentages(self):
        system = self.env['smartsolar.system'].create({
            'name': 'Distribution test',
            'code': 'DISTRIBUTION-TEST',
            'timezone': 'Asia/Ho_Chi_Minh',
        })
        device = self.env['smartsolar.device'].create({
            'name': 'Distribution GTI',
            'device_guid': 'DISTRIBUTION-GTI',
            'device_type': 'grid_tie_inverter',
            'system_id': system.id,
        })
        now = fields.Datetime.now()
        samples = [
            (now - timedelta(minutes=61), 10.0, 20.0),
            # Missing legacy keys used to be persisted as zero. It must not be
            # interpreted as a real reset followed by a full lifetime delta.
            (now - timedelta(minutes=55), 0.0, 0.0),
            (now - timedelta(minutes=50), 12.0, 25.0),
            (now - timedelta(minutes=10), 16.0, 30.0),
        ]
        for at, limiter_total, energy_total in samples:
            self.env['grid.tie.inverter'].create({
                'device_guid': device.device_guid,
                'device_id': device.id,
                'system_id': system.id,
                'record_date': at,
                'limiter_total': limiter_total,
                'energy_total': energy_total,
            })

        result = self.env['smartsolar.dashboard'].get_energy_distribution(
            time_range='1h', system_id=system.id)

        self.assertEqual(
            result['labels'], ['Điện inverter cấp tải', 'Điện lấy lưới'])
        self.assertAlmostEqual(result['data'][0], 6.0, places=3)
        self.assertAlmostEqual(result['data'][1], 10.0, places=3)
        self.assertEqual(result['percentages'], [37.5, 62.5])
        self.assertEqual(result['unit'], 'kWh')
        self.assertEqual(result['time_range'], '1h')

    def _distribution_fixture(self, offsets, output=180, grid=3, moving=False):
        system=self.env['smartsolar.system'].create({'name':'Pie power','code':'PIE-POWER'})
        device=self.env['smartsolar.device'].create({'name':'Pie GTI','device_guid':'PIE-GTI',
            'system_id':system.id,'device_type':'grid_tie_inverter'})
        now=fields.Datetime.now()
        for index, offset in enumerate(offsets):
            self.env['grid.tie.inverter'].create({'device_guid':device.device_guid,'device_id':device.id,
                'system_id':system.id,'record_date':now+timedelta(seconds=offset),
                'output_power':output,'limiter_power':grid,
                'limiter_total':1+index*0.00005 if moving else 0,
                'energy_total':2+index*0.003 if moving else 2,
                'counter_validity':{'limiter_total':True,'energy_total':True}})
        self.env.flush_all()
        return system,now

    def test_stalled_counter_cannot_claim_all_grid_while_inverter_supplies_load(self):
        system,now=self._distribution_fixture([-600,-540,-480,-420,-360,-300])
        result=self.env['smartsolar.dashboard'].get_energy_distribution('1h',system.id)
        self.assertTrue(result['estimated'])
        self.assertAlmostEqual(result['data'][0],0.015)
        self.assertAlmostEqual(result['data'][1],0.00025)
        self.assertEqual(result['percentages'],[98.4,1.6])
        self.assertGreater(result['coverage_pct'],0)
        self.assertLess(result['coverage_pct'],100)

    def test_counter_branch_scale_mismatch_falls_back_on_complete_power_coverage(self):
        from unittest.mock import patch
        system,now=self._distribution_fixture(list(range(-3600,1,60)),moving=True)
        with patch.object(fields.Datetime,'now',return_value=now):
            result=self.env['smartsolar.dashboard'].get_energy_distribution('1h',system.id)
        self.assertTrue(result['estimated'])
        self.assertEqual(result['coverage_pct'],100)
        self.assertEqual(result['percentages'],[98.4,1.6])
        self.assertIn('ánh xạ',result['reason'])

    def test_valid_zero_power_and_counters_do_not_make_a_grid_share(self):
        system,now=self._distribution_fixture([-120,-60],output=0,grid=0)
        result=self.env['smartsolar.dashboard'].get_energy_distribution('1h',system.id)
        self.assertEqual(result['data'],[0,0])
        self.assertEqual(result['percentages'],[0,0])
        self.assertFalse(result['estimated'])

    def test_outage_does_not_create_estimated_energy(self):
        system,now=self._distribution_fixture([-1000,-400])
        result=self.env['smartsolar.dashboard'].get_energy_distribution('1h',system.id)
        self.assertFalse(result['available'])
        self.assertEqual(result['data'],[None,None])

    def test_small_live_grid_energy_is_not_rounded_to_zero(self):
        system,now=self._distribution_fixture([-100,-40])
        result=self.env['smartsolar.dashboard'].get_energy_distribution('2min',system.id)
        self.assertAlmostEqual(result['data'][1],0.00005)
        self.assertGreater(result['percentages'][1],0)

    def test_durable_power_summary_can_estimate_distribution_without_raw(self):
        system,now=self._distribution_fixture([])
        device=self.env['smartsolar.device'].search([('system_id','=',system.id)],limit=1)
        at=(now-timedelta(days=2)).replace(hour=17,minute=0,second=0,microsecond=0)
        self.env['grid.tie.inverter.summary'].create({'bucket_type':'day','bucket_start':at,
            'device_id':device.id,'system_id':system.id,'quality_version':4,'sample_count':100,
            'power_energy':{'output_power':{'value':1.8,'covered_seconds':36000},
                            'grid_import_power':{'value':0.03,'covered_seconds':36000}},
            'counter_quality':{'limiter_total':{'reliable':False},'energy_total':{'reliable':False}}})
        self.env.flush_all()
        result=self.env['smartsolar.dashboard'].get_energy_distribution('3month',system.id)
        self.assertTrue(result['estimated'])
        self.assertEqual(result['data'],[1.8,0.03])
        self.assertEqual(result['percentages'],[98.4,1.6])
        self.assertEqual(result['source'],'summary_power')

    def test_grid_dependency_kpi_does_not_keep_the_rejected_counter_ratio(self):
        system,now=self._distribution_fixture([-600,-540,-480,-420,-360,-300])
        result=self.env['smartsolar.dashboard'].get_overview_kpi(system.id)
        self.assertTrue(result['grid_dependency_estimated'])
        self.assertEqual(result['grid_dependency_pct'],1.6)
        self.assertGreater(result['grid_dependency_coverage_pct'],0)

    def test_daily_consumption_reuses_branch_validation_and_keeps_missing_days(self):
        from datetime import datetime
        from unittest.mock import patch
        dashboard = self.env['smartsolar.dashboard']
        start, end = datetime(2026, 10, 6, 17), datetime(2026, 10, 8, 17)
        flows = [dict(data=[1.8, 0.03], available=True, estimated=True, coverage_pct=75),
                 dict(data=[None, None], available=False)]
        with patch.object(type(dashboard), '_energy_distribution_for_range', side_effect=flows) as calculate:
            result = dashboard.get_energy_comparison('1week', 123, date_bounds=(start, end))
        self.assertEqual(result['labels'], ['2026-10-07', '2026-10-08'])
        self.assertEqual(result['inverter_kwh'], [1.8, None])
        self.assertEqual(result['grid_kwh'], [0.03, None])
        self.assertEqual(result['total_kwh'], [1.83, None])
        self.assertEqual(result['estimated'], [True, False])
        self.assertEqual(calculate.call_args_list[0].args[1:4], (start, datetime(2026, 10, 7, 17), 123))
        self.assertEqual(calculate.call_args_list[1].args[1:4], (datetime(2026, 10, 7, 17), end, 123))

    def test_daily_consumption_matches_distribution_on_real_power_samples(self):
        from unittest.mock import patch
        from ..models.smartsolar_dashboard import TIME_RANGE_CONFIG
        system, now = self._distribution_fixture([-120, -60], output=600, grid=60)
        dashboard = self.env['smartsolar.dashboard']
        start, end = now-timedelta(seconds=120), now-timedelta(seconds=60)
        with patch.object(type(dashboard), '_resolve_time_range', return_value=(TIME_RANGE_CONFIG['1h'], start, end)):
            result = dashboard.get_energy_comparison('1h', system.id)
            flow = dashboard.get_energy_distribution('1h', system.id)
        self.assertEqual(result['inverter_kwh'], [round(flow['data'][0], 3)])
        self.assertEqual(result['grid_kwh'], [round(flow['data'][1], 3)])
        self.assertEqual(result['total_kwh'], [0.011])
        self.assertEqual(result['estimated'], [True])

    def test_daily_retained_energy_validates_both_branches(self):
        from types import SimpleNamespace
        dashboard = self.env['smartsolar.dashboard']
        row = SimpleNamespace(quality_version=4, limiter_energy_kwh=2, energy_kwh=1,
            counter_quality={'limiter_total': {'reliable': True}, 'energy_total': {'reliable': True}})
        result = dashboard._daily_summary_distribution([row], 86400)
        self.assertEqual(result['data'], [2, 1])
        self.assertFalse(result['estimated'])
        row.counter_quality = {}
        row.power_energy = {'output_power': {'value': 1.8, 'covered_seconds': 36000},
                            'grid_import_power': {'value': 0.03, 'covered_seconds': 36000}}
        result = dashboard._daily_summary_distribution([row], 86400)
        self.assertEqual(result['data'], [1.8, 0.03])
        self.assertTrue(result['estimated'])
        row.power_energy['grid_import_power']['covered_seconds'] = 100
        self.assertFalse(dashboard._daily_summary_distribution([row], 86400)['available'])
