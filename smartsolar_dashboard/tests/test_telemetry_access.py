from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged
from odoo.tests.common import new_test_user


@tagged('post_install', '-at_install')
class TestTelemetryAccess(TransactionCase):
    def test_reader_and_analytics_stay_in_company(self):
        companies = self.env.company | self.env['res.company'].create({'name': 'Other solar company'})
        reader = new_test_user(self.env, login='solar_telemetry_reader', groups='base.group_user',
                               company_id=companies[0].id, company_ids=[(6, 0, companies[:1].ids)])
        systems = self.env['smartsolar.system']
        devices = self.env['smartsolar.device']
        raw = self.env['grid.tie.inverter']
        for index, company in enumerate(companies, start=1):
            system = systems.create({'name': f'Solar {index}', 'code': f'SOLAR-{index}',
                                     'company_id': company.id})
            device = devices.create({'name': 'Inverter', 'system_id': system.id,
                                     'device_type': 'grid_tie_inverter',
                                     'device_guid': f'telemetry-access-{index}'})
            raw |= raw.create({'system_id': system.id, 'device_id': device.id,
                               'device_guid': device.device_guid,
                               'record_date': fields.Datetime.now() - timedelta(hours=2),
                               'output_power': index * 200})
            systems |= system
        self.env.flush_all()

        scoped_systems = self.env['smartsolar.system'].with_user(reader)
        self.assertEqual(scoped_systems.search([('id', 'in', systems.ids)]).ids, systems[:1].ids)
        self.assertEqual(scoped_systems._realtime_channels(), [f'smartsolar.realtime.{systems[0].id}'])
        self.assertEqual(scoped_systems._realtime_channels(systems[1].id), [])
        with self.assertRaises(AccessError):
            raw[0].with_user(reader).write({'output_power': 999})
        with self.assertRaises(AccessError):
            systems[0].with_user(reader).read(['mqsolar_cloud_token'])

        websocket = self.env['ir.websocket'].with_user(reader)
        from odoo.addons.bus.models.ir_websocket import IrWebsocket
        requested = ['broadcast', 'smartsolar.realtime.all',
                     *(f'smartsolar.realtime.{system.id}' for system in systems)]
        with patch.object(IrWebsocket, '_build_bus_channel_list', autospec=True, side_effect=lambda _, channels: channels):
            channels = websocket._build_bus_channel_list(requested)
            self.assertEqual([channel for channel in channels if isinstance(channel, str)],
                             ['broadcast', f'smartsolar.realtime.{systems[0].id}'])

        dashboard = self.env['smartsolar.dashboard'].with_user(reader)
        self.assertEqual(dashboard.get_heatmap_data()['series']['grid_out']['max_val'], 200)
        self.env['smartsolar.dashboard']._cron_refresh_heatmap_cache()
        cached = dashboard.with_context(smartsolar_dashboard_read_ledger=True)
        self.assertEqual(cached.get_heatmap_data()['series']['grid_out']['max_val'], 200)
        with self.assertRaises(AccessError):
            cached.get_heatmap_data(systems[1].id)
