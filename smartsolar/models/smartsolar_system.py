# -*- coding: utf-8 -*-
from datetime import timedelta
from urllib.parse import urlencode, quote
import json
import logging
import math
import time
import pytz
from psycopg2.errors import SerializationFailure

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)


class SmartSolarSystem(models.Model):
    _name = 'smartsolar.system'
    _description = 'He thong nang luong mat troi'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'name'

    @api.model
    def _realtime_channels(self, system_id=None):
        if not self.env.user.has_group('base.group_user'):
            return []
        domain = [('active', '=', True)]
        if system_id is not None:
            domain.append(('id', '=', system_id))
        return [f'smartsolar.realtime.{system.id}' for system in self.search(domain)]

    name = fields.Char(string='Ten he thong', required=True, index=True, tracking=True)
    code = fields.Char(string='Ma he thong', required=True, index=True, tracking=True)
    active = fields.Boolean(string='Kich hoat', default=True)

    installation_date = fields.Date(string='Ngay lap dat')
    location = fields.Char(string='Vi tri lap dat')
    timezone = fields.Selection(
        selection=lambda self: [(tz, tz) for tz in pytz.all_timezones],
        string='Mui gio du lieu',
        default='Asia/Ho_Chi_Minh',
        required=True,
        help='Dung de chia bucket theo ngay van hanh cua he thong.',
    )
    capacity = fields.Float(string='Cong suat (kW)', digits=(16, 2))
    description = fields.Text(string='Mo ta')

    state = fields.Selection([
        ('draft', 'Nhap'),
        ('installed', 'Da lap dat'),
        ('operating', 'Dang van hanh'),
        ('maintenance', 'Bao tri'),
        ('inactive', 'Ngung hoat dong'),
    ], string='Trang thai', default='draft', tracking=True)

    company_id = fields.Many2one('res.company', string='Cong ty', default=lambda self: self.env.company)
    user_id = fields.Many2one('res.users', string='Nguoi phu trach', default=lambda self: self.env.user)
    device_ids = fields.One2many('smartsolar.device', 'system_id', string='Thiet bi')
    device_count = fields.Integer(string='So luong thiet bi', compute='_compute_device_count')

    mqsolar_ws_url = fields.Char(
        string='MQSolar WebSocket URL',
        default='wss://api.manhquansolar.io.vn/ws',
        required=True,
        groups='base.group_system',
        help='Endpoint websocket MQSolar. Token duoc them vao query string token=...',
    )
    mqsolar_cloud_token = fields.Char(string='MQSolar Cloud Token', groups='base.group_system')
    mqsolar_ws_listen_seconds = fields.Integer(
        string='Thoi gian lang nghe WS (giay)',
        default=20,
        help='Moi lan sync se subscribe device va nghe websocket trong khoang thoi gian nay.',
    )

    _sql_constraints = [
        ('code_unique', 'unique(code)', 'Ma he thong phai la duy nhat!')
    ]

    @api.depends('device_ids')
    def _compute_device_count(self):
        for record in self:
            record.device_count = len(record.device_ids)

    def action_open_devices(self):
        self.ensure_one()
        return {
            'name': _('Thiet bi Smart Solar'),
            'type': 'ir.actions.act_window',
            'res_model': 'smartsolar.device',
            'view_mode': 'tree,form',
            'domain': [('system_id', '=', self.id)],
            'context': {'default_system_id': self.id},
        }

    @api.constrains('capacity')
    def _check_capacity(self):
        for record in self:
            if record.capacity and record.capacity <= 0:
                raise ValidationError(_('Cong suat phai lon hon 0!'))

    @api.depends('name', 'code')
    def _compute_display_name(self):
        for record in self:
            if record.code:
                record.display_name = f"[{record.code}] {record.name or ''}"
            else:
                record.display_name = record.name or ''

    def action_install(self):
        self.write({'state': 'installed'})

    def action_start_operating(self):
        self.write({'state': 'operating'})

    def action_maintenance(self):
        self.write({'state': 'maintenance'})

    def action_inactive(self):
        self.write({'state': 'inactive'})

    def action_draft(self):
        self.write({'state': 'draft'})

    def _build_mqsolar_ws_url(self):
        self.ensure_one()
        base_url = self.mqsolar_ws_url or 'wss://api.manhquansolar.io.vn/ws'
        token = self.mqsolar_cloud_token or ''

        if '{token}' in base_url:
            return base_url.format(token=quote(token, safe=''))
        if 'token=' in base_url:
            return base_url

        separator = '&' if '?' in base_url else '?'
        return f'{base_url}{separator}{urlencode({"token": token})}'

    def action_sync_mqsolar_websocket(self):
        self.ensure_one()
        self.check_access('write')
        result = self._sync_devices_from_mqsolar_websocket()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('MQSolar WebSocket'),
                'message': _('Dong bo WebSocket thanh cong') if result else _('Khong nhan duoc du lieu WebSocket'),
                'type': 'success' if result else 'warning',
                'sticky': False,
            }
        }

    def _sync_devices_from_mqsolar_websocket(self, devices=None):
        """Connect to MQSolar websocket once and create raw records for received messages."""
        self.ensure_one()
        from ..services.websocket_listener import LOCK_NAMESPACE
        # Same lock as the continuous collector: cron/manual must not subscribe twice.
        self.env.cr.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', [LOCK_NAMESPACE, self.id])
        if not self.env.cr.fetchone()[0]:
            return False
        devices = devices or self.device_ids.filtered(lambda d: d.active)
        devices = devices.filtered(lambda d: d.device_guid)
        if not devices:
            _logger.warning('System %s: khong co device active de subscribe websocket', self.name)
            return False

        if not self.mqsolar_cloud_token:
            for device in devices:
                device._record_sync_result('auth_failed', 'Thieu MQSolar Cloud Token')
            return False

        try:
            import websocket
        except ImportError:
            msg = 'Missing python dependency: websocket-client'
            _logger.error(msg)
            for device in devices:
                device._record_sync_result('api_error', msg)
            return False

        ws = None
        received_count = 0
        devices_by_guid = {str(device.device_guid): device for device in devices}
        device_guids = list(devices_by_guid.keys())
        listen_seconds = max(1, min(int(self.mqsolar_ws_listen_seconds or 20), 55))
        # Chỉ giữ message cuối cùng của mỗi device
        latest_messages = {}

        try:
            ws = websocket.create_connection(self._build_mqsolar_ws_url(), timeout=10)
            ws.send(json.dumps({
                'topic': 'subscribe',
                'payload': {
                    'devices': device_guids,
                },
            }))

            deadline = time.monotonic() + listen_seconds
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                ws.settimeout(max(1, min(5, remaining)))
                try:
                    message = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue

                if not message:
                    continue

                try:
                    data = json.loads(message)
                except ValueError:
                    _logger.warning('System %s: websocket message khong phai JSON', self.name)
                    continue

                device_guid = str(data.get('deviceId') or '')
                if not device_guid:
                    if data.get('ok') and data.get('subscribed'):
                        _logger.info('System %s: subscribed MQSolar devices %s', self.name, data.get('subscribed'))
                    continue

                if device_guid not in devices_by_guid:
                    _logger.info('System %s: bo qua deviceId khong co trong Odoo: %s', self.name, device_guid)
                    continue

                data['_received_at'] = time.time()
                latest_messages[device_guid] = data

                # Push lên bus ngay lập tức — dùng cursor riêng để commit ngay
                device = devices_by_guid[device_guid]
                try:
                    with self.env.registry.cursor() as bus_cr:
                        bus_env = self.env(cr=bus_cr)
                        bus_env['smartsolar.device'].browse(device.id)._send_mqsolar_realtime(data)
                except Exception as bus_err:
                    _logger.warning('Realtime bus push failed: %s', bus_err)

            # Tạo 1 record cho mỗi device sau khi hết thời gian lắng nghe
            for device_guid, data in latest_messages.items():
                device = devices_by_guid[device_guid]
                if device._sync_data_from_mqsolar_message(data):
                    received_count += 1

            return bool(received_count)

        except Exception as e:
            _logger.error('Error syncing MQSolar websocket system %s: %s', self.name, str(e), exc_info=True)
            for device in devices:
                device._record_sync_result('network_error', str(e))
            return False
        finally:
            if ws:
                try:
                    ws.close()
                except Exception:
                    pass

    @api.model
    def _sync_all_systems_data(self):
        systems = self.search([
            ('active', '=', True),
            ('device_ids', '!=', False),
        ])
        for system in systems:
            try:
                system._sync_devices_from_mqsolar_websocket()
            except Exception as e:
                _logger.error('Error syncing system %s (ID: %s): %s', system.name, system.id, str(e), exc_info=True)
        return True

    @api.model
    def _summary_lookback(self, key, sources, buffer, seconds):
        """Replay the normal buffer plus time since the last successful run.

        On first use, rebuild from the oldest available source. Checkpoints are
        saved in the same transaction as summaries, so failures never advance them.
        """
        value = self.env['ir.config_parameter'].sudo().get_param(key)
        try:
            anchor = fields.Datetime.to_datetime(value) if value else None
        except (TypeError, ValueError):
            anchor = None
        if anchor is None:
            dates = []
            for model, date_field, domain in sources:
                first = self.env[model].search(domain, order=date_field, limit=1)
                if first and first[date_field]:
                    dates.append(first[date_field])
            anchor = min(dates) if dates else None
        if anchor is None:
            return buffer
        elapsed = (fields.Datetime.now() - anchor).total_seconds()
        return max(buffer, math.ceil(elapsed / seconds) + buffer)

    @api.model
    def _cron_aggregate_hourly(self):
        key = 'smartsolar.summary_hourly_last_success'
        started = fields.Datetime.now()
        hours = self._summary_lookback(key, [
            ('charge.power', 'record_date', []),
            ('grid.tie.inverter', 'record_date', []),
        ], buffer=48, seconds=3600)
        # Let the cron transaction fail if any source cannot be aggregated.
        self.env['charge.power.summary']._aggregate_hourly(hours)
        self.env['grid.tie.inverter.summary']._aggregate_hourly(hours)
        try:
            with self.env.cr.savepoint():
                self._update_summary_heartbeats(started - timedelta(hours=hours + 1))
        except SerializationFailure:
            # Live ingestion can update the same device. The heartbeat is display
            # metadata and can catch up on the next run.
            _logger.warning('Deferred summary heartbeat update due to concurrent device writes')
        self.env['ir.config_parameter'].sudo().set_param(key, started)
        return True

    @api.model
    def _update_summary_heartbeats(self, since):
        self.env.cr.execute("""
            WITH completed AS (
                SELECT device_id, 'charge_power' AS kind, MAX(bucket_start) AS latest
                  FROM charge_power_summary WHERE bucket_type='hour' AND bucket_start >= %s GROUP BY device_id
                UNION ALL
                SELECT device_id, 'grid_tie_inverter', MAX(bucket_start)
                  FROM grid_tie_inverter_summary WHERE bucket_type='hour' AND bucket_start >= %s GROUP BY device_id
            )
            UPDATE smartsolar_device device
               SET last_summarized_through = completed.latest + INTERVAL '1 hour'
              FROM completed
             WHERE device.id=completed.device_id AND device.device_type=completed.kind
               AND (device.last_summarized_through IS NULL
                    OR device.last_summarized_through < completed.latest + INTERVAL '1 hour')
        """, [since, since])
        self.env['smartsolar.device'].invalidate_model(['last_summarized_through'])

    @api.model
    def _cron_aggregate_daily(self):
        # Daily jobs must see complete hourly data, regardless of cron ordering.
        self._cron_aggregate_hourly()
        key = 'smartsolar.summary_daily_last_success'
        started = fields.Datetime.now()
        days = self._summary_lookback(key, [
            ('charge.power.summary', 'bucket_start', [('bucket_type', '=', 'hour')]),
            ('grid.tie.inverter.summary', 'bucket_start', [('bucket_type', '=', 'hour')]),
        ], buffer=7, seconds=86400)
        self.env['charge.power.summary']._aggregate_daily(days)
        self.env['grid.tie.inverter.summary']._aggregate_daily(days)
        self.env['ir.config_parameter'].sudo().set_param(key, started)
        return True

    @api.model
    def _backfill_summaries(self, days=30):
        """Rebuild the retained summary window after an aggregation change.

        This is intentionally an explicit maintenance entry point instead of a
        module-install hook: large databases can choose a suitable maintenance
        window. The operation is idempotent because every bucket is upserted.
        """
        days = max(1, int(days))
        with self.env.cr.savepoint():
            self.env['charge.power.summary']._aggregate_hourly(days * 24)
        with self.env.cr.savepoint():
            self.env['grid.tie.inverter.summary']._aggregate_hourly(days * 24)
        with self.env.cr.savepoint():
            self.env['charge.power.summary']._aggregate_daily(days)
        with self.env.cr.savepoint():
            self.env['grid.tie.inverter.summary']._aggregate_daily(days)
        return True

    @api.model
    def _cron_purge_old_data(self):
        # Never remove source data after a failed aggregation.
        self._cron_aggregate_daily()
        ICP = self.env['ir.config_parameter'].sudo()
        now = fields.Datetime.now()

        def _to_int(value, default):
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        raw_days = _to_int(ICP.get_param('smartsolar.raw_retention_days', '30'), 30)
        hourly_days = _to_int(ICP.get_param('smartsolar.hourly_retention_days', '365'), 365)
        daily_days = _to_int(ICP.get_param('smartsolar.daily_retention_days', '0'), 0)

        if raw_days > 0:
            cutoff = (now - timedelta(days=raw_days)).replace(minute=0, second=0, microsecond=0)
            # Retention keeps hourly summaries available after raw expires.
            self.env.cr.execute("SELECT set_config('smartsolar.raw_retention_purge', 'on', true)")
            for table in ('charge_power', 'grid_tie_inverter'):
                self.env.cr.execute(
                    f"DELETE FROM {table} WHERE record_date < %s", [cutoff]
                )
                _logger.info('[purge] %s: deleted %s rows older than %s', table, self.env.cr.rowcount, cutoff)
            self.env.cr.execute("SELECT set_config('smartsolar.raw_retention_purge', 'off', true)")

        if hourly_days > 0:
            cutoff = now - timedelta(days=hourly_days)
            for table in ('charge_power_summary', 'grid_tie_inverter_summary'):
                self.env.cr.execute(
                    f"DELETE FROM {table} WHERE bucket_type = 'hour' AND bucket_start < %s",
                    [cutoff],
                )
                _logger.info('[purge] %s hourly: deleted %s rows older than %s', table, self.env.cr.rowcount, cutoff)

        if daily_days > 0:
            cutoff = now - timedelta(days=daily_days)
            for table in ('charge_power_summary', 'grid_tie_inverter_summary'):
                self.env.cr.execute(
                    f"DELETE FROM {table} WHERE bucket_type = 'day' AND bucket_start < %s",
                    [cutoff],
                )
                _logger.info('[purge] %s daily: deleted %s rows older than %s', table, self.env.cr.rowcount, cutoff)

        return True
