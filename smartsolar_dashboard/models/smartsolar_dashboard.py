# -*- coding: utf-8 -*-
"""Dashboard aggregation logic cho Smart Solar."""
from datetime import timedelta, timezone
from collections import OrderedDict, defaultdict
from zoneinfo import ZoneInfo
from itertools import groupby

from odoo import models, fields, api, _
from odoo.addons.smartsolar.models.telemetry_access import execute_telemetry_read
from .electricity_tariff import DEFAULT_RATES, electricity_bill

_UTC7 = timezone(timedelta(hours=7))
RAW_PV_POWER = "COALESCE((sample_window->'metrics'->'pv_input_w'->>'average')::double precision, pv_voltage * pv_current)"
RAW_BATTERY_POWER = "COALESCE((sample_window->'metrics'->'battery_output_w'->>'average')::double precision, bat_voltage * bat_current)"


def _raw_peak(metric):
    return (f"COALESCE((sample_window->'metrics'->'{metric}'->'statistics'->>'max')"
            f"::double precision, {metric})")


def _to_local(dt, timezone_name='Asia/Ho_Chi_Minh'):
    """Convert an Odoo naive UTC datetime to the system's operating timezone."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        target = ZoneInfo(timezone_name or 'Asia/Ho_Chi_Minh')
    except (KeyError, ValueError):
        target = _UTC7
    return dt.astimezone(target)


def _to_utc7(dt):
    """Backward-compatible helper for responses that are not system-scoped."""
    return _to_local(dt)


TIME_RANGE_CONFIG = {
    '2min': {'delta': 120,     'source': 'raw',
             'truncate_expr': "date_trunc('second', record_date)",
             'bucket': 'second'},
    '1h':   {'delta': 3600,    'source': 'raw',
             'truncate_expr': "date_trunc('minute', record_date)",
             'bucket': 'minute'},
    '6h':   {'delta': 21600,   'source': 'raw',
             'truncate_expr': "to_timestamp(floor(extract(epoch from record_date) / 300) * 300)",
             'bucket': '5min'},
    '12h':  {'delta': 43200,   'source': 'raw',
             'truncate_expr': "to_timestamp(floor(extract(epoch from record_date) / 600) * 600)",
             'bucket': '10min'},
    '24h':  {'delta': 86400,   'source': 'raw',
             'truncate_expr': "to_timestamp(floor(extract(epoch from record_date) / 1800) * 1800)",
             'bucket': '30min'},
    '1week':  {'delta': 604800,  'source': 'hourly',
               'truncate_expr': "bucket_start",
               'bucket': 'hour'},
    '1month': {'delta': 2592000, 'source': 'daily',
               'truncate_expr': "bucket_start",
               'bucket': 'day'},
    '3month': {'delta': 7776000,   'source': 'daily',
               'truncate_expr': "bucket_start",
               'bucket': 'day'},
    '6month': {'delta': 15552000,  'source': 'daily',
               'truncate_expr': "bucket_start",
               'bucket': 'day'},
    '1year':  {'delta': 31536000,  'source': 'daily',
               'truncate_expr': "date_trunc('week', bucket_start + INTERVAL '7 hours') - INTERVAL '7 hours'",
               'bucket': 'week'},
    '5year':  {'delta': 157680000, 'source': 'daily',
               'truncate_expr': "date_trunc('month', bucket_start + INTERVAL '7 hours') - INTERVAL '7 hours'",
               'bucket': 'month'},
}

TABLES = {
    'charge_power': {
        'raw': 'charge_power',
        'summary': 'charge_power_summary',
    },
    'grid_tie_inverter': {
        'raw': 'grid_tie_inverter',
        'summary': 'grid_tie_inverter_summary',
    },
}


class SmartSolarDashboard(models.AbstractModel):
    _name = 'smartsolar.dashboard'
    _description = 'Smart Solar Dashboard Aggregator'

    def _get_system_timezone(self, system_id=None):
        if system_id:
            system = self.env['smartsolar.system'].browse(int(system_id)).exists()
            if system:
                return system.timezone or 'Asia/Ho_Chi_Minh'
        return 'Asia/Ho_Chi_Minh'

    def _get_safe_timezone(self, system_id=None):
        timezone_name = self._get_system_timezone(system_id)
        try:
            ZoneInfo(timezone_name)
        except (KeyError, ValueError):
            timezone_name = 'Asia/Ho_Chi_Minh'
        return timezone_name.replace("'", "''")

    @api.model
    def _get_settings(self):
        Param = self.env['ir.config_parameter'].sudo()
        return {
            'electricity_price': float(Param.get_param('smartsolar.electricity_price', 2500.0) or 0),
            'tariff': {
                'mode': Param.get_param('smartsolar.tariff_mode', 'tiered'),
                'flat_price': float(Param.get_param('smartsolar.electricity_price', 2500.0) or 0),
                'vat_pct': float(Param.get_param('smartsolar.electricity_vat', 8.0) or 0),
                'rates': [float(Param.get_param(f'smartsolar.five_tier_{i}_price', rate) or 0)
                          for i, rate in enumerate(DEFAULT_RATES, 1)],
            },
            'billing_scope': Param.get_param('smartsolar.billing_scope', 'per_system'),
            'co2_factor': float(Param.get_param('smartsolar.co2_factor', 0.5) or 0),
            'currency_symbol': Param.get_param('smartsolar.currency_symbol', '₫'),
            'refresh_interval': int(Param.get_param('smartsolar.dashboard_refresh', 60) or 0),
            'temperature_alert': float(Param.get_param('smartsolar.temperature_alert', 60.0) or 0),
        }

    @api.model
    def _resolve_time_range(self, time_range, system_id=None):
        if time_range in ('today', 'this_month'):
            cfg = dict(TIME_RANGE_CONFIG['24h'])
            date_to = fields.Datetime.now()
            tz = ZoneInfo(self._get_system_timezone(system_id))
            midnight = date_to.replace(tzinfo=timezone.utc).astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
            if time_range == 'this_month':
                midnight = midnight.replace(day=1)
            date_from = midnight.astimezone(timezone.utc).replace(tzinfo=None)
            cfg['delta'] = (date_to-date_from).total_seconds()
            return cfg, date_from, date_to
        cfg = dict(TIME_RANGE_CONFIG.get(time_range) or TIME_RANGE_CONFIG['24h'])
        if cfg['source'] == 'daily' and cfg['bucket'] in ('week', 'month'):
            timezone_name = self._get_safe_timezone(system_id)
            local_value = (
                "timezone('{tz}', bucket_start AT TIME ZONE 'UTC')"
                .format(tz=timezone_name)
            )
            cfg['truncate_expr'] = (
                "timezone('UTC', timezone('{tz}', date_trunc('{bucket}', {local})))"
                .format(tz=timezone_name, bucket=cfg['bucket'], local=local_value)
            )
        date_to = fields.Datetime.now()
        date_from = date_to - timedelta(seconds=cfg['delta'])
        return cfg, date_from, date_to

    def _summary_edge_ranges(self, cfg, date_from, date_to, system_id=None):
        """Return raw ranges for partial buckets at both ends of a summary query."""
        if cfg['source'] == 'hourly':
            inner_start = date_from.replace(minute=0, second=0, microsecond=0)
            if inner_start < date_from:
                inner_start += timedelta(hours=1)
            inner_end = date_to.replace(minute=0, second=0, microsecond=0)
            raw_cfg = {'truncate_expr': "date_trunc('hour', record_date)"}
        elif cfg['source'] == 'daily' and cfg['bucket'] == 'day':
            tz = ZoneInfo(self._get_system_timezone(system_id))
            start_local = date_from.replace(tzinfo=timezone.utc).astimezone(tz)
            end_local = date_to.replace(tzinfo=timezone.utc).astimezone(tz)
            start_floor = start_local.replace(hour=0, minute=0, second=0, microsecond=0)
            inner_start_local = start_floor if start_floor == start_local else start_floor + timedelta(days=1)
            inner_end_local = end_local.replace(hour=0, minute=0, second=0, microsecond=0)
            inner_start = inner_start_local.astimezone(timezone.utc).replace(tzinfo=None)
            inner_end = inner_end_local.astimezone(timezone.utc).replace(tzinfo=None)
            safe_tz = self._get_safe_timezone(system_id)
            raw_cfg = {
                'truncate_expr': (
                    "timezone('UTC', timezone('{tz}', date_trunc('day', "
                    "timezone('{tz}', record_date AT TIME ZONE 'UTC'))))"
                ).format(tz=safe_tz)
            }
        else:
            return []

        if inner_start >= inner_end:
            return [(raw_cfg, date_from, date_to)]
        ranges = []
        if date_from < inner_start:
            ranges.append((raw_cfg, date_from, min(inner_start, date_to)))
        if inner_end < date_to:
            ranges.append((raw_cfg, max(inner_end, date_from), date_to))
        return ranges

    @staticmethod
    def _merge_rows(rows):
        """Merge non-overlapping raw edge rows with complete summary rows."""
        return [row for _bucket, row in sorted(
            ((row[0], row) for row in rows), key=lambda item: item[0])]

    # ------------------------------------------------------------------
    # Overview KPI
    # ------------------------------------------------------------------
    @api.model
    def get_overview_kpi(self, system_id=None, daily_cache=None, end_at=None):
        settings = self._get_settings()
        System = self.env['smartsolar.system']
        Device = self.env['smartsolar.device']

        sys_domain = [('active', '=', True)]
        dev_domain = [('active', '=', True)]
        if system_id:
            sys_domain.append(('id', '=', int(system_id)))
            dev_domain.append(('system_id', '=', int(system_id)))

        total_systems = System.search_count(sys_domain)
        devices = Device.search(dev_domain)
        now = fields.Datetime.now()
        total_devices = len(devices)
        online_devices = sum(device._telemetry_is_online(now) for device in devices)
        offline_devices = total_devices - online_devices
        capacity_kw = sum(System.search(sys_domain).mapped('capacity') or [0])
        current_power_w = self._get_current_total_power(system_id)
        today_kwh = self._get_today_energy(system_id)
        lifetime = self.env['smartsolar.lifetime'].get_totals(system_id)
        total_kwh = lifetime['inverter_kwh']
        total_limiter_kwh = lifetime['grid_kwh']
        total_pv_kwh = lifetime['pv_kwh']
        today_pv_kwh = self._get_today_pv_energy(system_id)
        today_grid_export_kwh = self._get_today_grid_export(system_id)
        today_grid_import_kwh = self._get_today_grid_import(system_id)
        capacity_w = capacity_kw * 1000.0
        efficiency = (current_power_w / capacity_w * 100.0) if capacity_w > 0 else 0.0
        co2_total_kg = round(total_kwh * settings['co2_factor'], 2) if total_kwh is not None else None

        # Hệ hybrid: PV → MPPT → Pin → GTI → Lưới
        # today_pv_kwh = MPPT today_kwh (điện PV thu được sạc vào pin)
        # today_kwh (=GTI energy_today) = điện hòa lưới thực tế
        # today_grid_import_kwh = limiter_today (điện lấy từ lưới vào)

        # Self-consumption: % điện PV không xuất lưới (dùng sạc pin / tải nhà)
        # = (PV_thu - Hoa_luoi) / PV_thu
        pv_self_use = max(today_pv_kwh - today_kwh, 0)
        self_consumption_pct = round(pv_self_use / today_pv_kwh * 100, 1) if today_pv_kwh > 0 else 0.0

        # Validate the same branch sources used by the distribution chart.
        # Do not leave the adjacent KPI using the rejected counter mapping.
        supplied = self.get_energy_distribution('today', system_id)
        valid_flow = supplied['available'] and sum(value or 0 for value in supplied['data']) > 0
        grid_dependency_pct = supplied['percentages'][1] if valid_flow else None

        # Yield: sản lượng hòa lưới / công suất danh định
        yield_kwh_per_kwp = round(today_kwh / capacity_kw, 3) if capacity_kw > 0 else 0.0

        # CO2 tree equivalent
        co2_trees = round(co2_total_kg / 21.77, 1) if co2_total_kg is not None else None
        # Peak power time
        peak = self._get_peak_power_time(system_id)
        pv_peak = self._get_today_power_peak('pv', system_id)
        load_peak = self._get_today_power_peak('load', system_id)
        # Performance alert
        perf_alert = self.get_performance_alert(system_id)

        return {
            'total_systems': total_systems,
            'total_devices': total_devices,
            'online_devices': online_devices,
            'offline_devices': offline_devices,
            'current_power_w': round(current_power_w, 2),
            'current_power_kw': round(current_power_w / 1000.0, 3),
            'capacity_kw': round(capacity_kw, 2),
            'efficiency': round(efficiency, 1),
            'today_kwh': round(today_kwh, 3),
            'total_kwh': total_kwh,
            'co2_saved_kg': round(today_kwh * settings['co2_factor'], 2),
            'co2_total_kg': co2_total_kg,
            'revenue_today': round(today_kwh * settings['electricity_price'], 0),
            'revenue_total': lifetime['saved'],
            'total_limiter_kwh': total_limiter_kwh,
            'total_pv_kwh': total_pv_kwh,
            'lifetime': lifetime,
            'currency_symbol': settings['currency_symbol'],
            'refresh_interval': settings['refresh_interval'],
            'temperature_alert': settings['temperature_alert'],
            'self_consumption_pct': self_consumption_pct,
            'grid_dependency_pct': grid_dependency_pct,
            'grid_dependency_estimated': supplied.get('estimated', False),
            'grid_dependency_coverage_pct': supplied.get('coverage_pct'),
            'grid_dependency_note': supplied.get('note'),
            'yield_kwh_per_kwp': yield_kwh_per_kwp,
            'co2_trees': co2_trees,
            'peak_hour': peak.get('hour'),
            'peak_power_w': peak.get('power_w', 0),
            'pv_peak': pv_peak,
            'load_peak': load_peak,
            'perf_alert': perf_alert.get('alert', False),
            'perf_deviation_pct': perf_alert.get('deviation_pct', 0),
            'energy_widgets': self.get_energy_widgets(system_id, settings, daily_cache, end_at),
        }

    @staticmethod
    def _build_energy_widgets(daily, pv_daily, price, today_date=None, tariff=None):
        """Aggregate daily branches without counting PV charging twice as load."""
        metrics = []
        for key, label, color in (
                ('grid_kwh', 'Lấy lưới', 'import'),
                ('inverter_kwh', 'Inverter cấp tải', 'inverter'),
                ('total_kwh', 'Tiêu thụ', 'load'),
                ('pv_kwh', 'Thu PV', 'pv')):
            values = pv_daily if key == 'pv_kwh' else daily[key]
            known = [(day, value) for day, value in zip(daily['labels'], values)
                     if value is not None]
            peak = max(known, key=lambda item: item[1]) if known else (None, None)
            metrics.append({
                'key': key, 'label': label, 'color': color,
                'today': (values[-1] if values and (
                    today_date is None or daily['labels'][-1] == today_date) else None),
                'month': round(sum(value for day, value in known), 3) if known else None,
                'peak_date': peak[0], 'peak_kwh': peak[1],
                'days_available': len(known),
            })
        tariff = tariff or {'mode': 'flat', 'flat_price': price, 'vat_pct': 0, 'rates': DEFAULT_RATES}
        # The two scenarios use the SAME observed days; missing branches cannot
        # produce a saving by comparing unmatched periods.
        pairs = [(a, b) for a, b in zip(daily['inverter_kwh'], daily['grid_kwh'])
                 if a is not None and b is not None]
        actual = electricity_bill(sum(b for a, b in pairs) if pairs else None, tariff)
        baseline = electricity_bill(sum(a + b for a, b in pairs) if pairs else None, tariff)
        today_saved = today_payable = None
        if (today_date and daily['labels'] and daily['labels'][-1] == today_date
                and metrics[0]['today'] is not None and metrics[1]['today'] is not None):
            # Apply today's usage on top of the month's existing tier usage.
            earlier = pairs[:-1]
            earlier_actual = electricity_bill(sum(b for a, b in earlier), tariff)['total']
            earlier_baseline = electricity_bill(sum(a + b for a, b in earlier), tariff)['total']
            today_payable = actual['total'] - earlier_actual
            today_saved = baseline['total'] - earlier_baseline - today_payable
        return {
            'metrics': metrics, 'days_in_period': len(daily['labels']),
            'estimated': any(daily['estimated']),
            'saved': baseline['total'] - actual['total'] if baseline and actual else None,
            'payable': actual['total'] if actual else None,
            'today_saved': today_saved,
            'today_payable': today_payable,
            'without_solar': baseline['total'] if baseline else None,
            'bill_subtotal': actual['subtotal'] if actual else None,
            'bill_tax': actual['tax'] if actual else None,
            'billing_days': len(pairs),
            'tariff_mode': tariff['mode'],
            'vat_pct': tariff['vat_pct'],
            'price': price,
            'today_note': daily['notes'][-1] if daily['notes'] else None,
            'today_coverage_pct': daily['coverage_pct'][-1] if daily['coverage_pct'] else None,
        }

    @api.model
    def get_energy_widgets(self, system_id=None, settings=None, daily_cache=None, end_at=None):
        settings = settings or self._get_settings()
        daily = self.get_energy_comparison('this_month', system_id, daily_cache, end_at)
        end = end_at or fields.Datetime.now()
        today = _to_local(end, self._get_system_timezone(system_id)).date().isoformat()
        result = self._build_energy_widgets(
            daily, daily['pv_kwh'], settings['electricity_price'], today,
            tariff=settings['tariff'])
        result['billing_scope'] = 'single' if system_id else settings['billing_scope']
        if not system_id and settings['billing_scope'] == 'per_system':
            # The tier allowance belongs to a meter, never to a sum of meters.
            systems = self.env['smartsolar.system'].search([])
            bills = []
            for system in systems:
                readings = self.get_energy_comparison('this_month', system.id, daily_cache, end_at)
                meter_today = _to_local(end, self._get_system_timezone(system.id)).date().isoformat()
                bills.append(self._build_energy_widgets(
                    readings, [None] * len(readings['labels']), settings['electricity_price'], meter_today,
                    tariff=settings['tariff']))
            result.update(self._sum_meter_bills(bills))
        return result

    @api.model
    def _get_daily_pv_energy(self, start, end, system_id=None):
        """PV by local day, using confirmed summaries or the daily MPPT register."""
        self.env.flush_all()
        tz = self._get_safe_timezone(system_id)
        scope = ' AND system_id = %s' if system_id else ''
        local_start = _to_local(start, self._get_system_timezone(system_id))
        first_midnight = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
        start_floor = first_midnight.astimezone(timezone.utc).replace(tzinfo=None)
        end_floor = _to_local(end, self._get_system_timezone(system_id)).replace(
            hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).replace(tzinfo=None)
        params = ([start, end_floor] + ([int(system_id)] if system_id else [])
                  + [start, end] + ([int(system_id)] if system_id else [])
                  + [start_floor, start] + ([int(system_id)] if system_id else [])
                  + [start != start_floor, local_start.date()])
        # Prefer confirmed completed-day summaries, which survive raw retention.
        # For other days, the daily PV register resets at midnight: sum per-device
        # daily maxima, never a MAX across the whole month.
        execute_telemetry_read(self.env, f"""
            WITH retained AS (
                SELECT timezone('{tz}', bucket_start AT TIME ZONE 'UTC')::date AS day,
                       device_id, energy_kwh AS kwh
                FROM charge_power_summary
                WHERE bucket_type = 'day' AND bucket_start >= %s
                  AND bucket_start < %s AND quality_version = 4
                  AND counter_quality->'total_kwh'->>'reliable' = 'true' {scope}
            ), raw_days AS (
                SELECT timezone('{tz}', record_date AT TIME ZONE 'UTC')::date AS day,
                       device_id, MAX(today_kwh) AS kwh
                FROM charge_power
                WHERE record_date >= %s AND record_date < %s {scope}
                GROUP BY day, device_id
            ), seeds AS (
                SELECT device_id, MAX(today_kwh) AS kwh FROM charge_power
                WHERE record_date >= %s AND record_date < %s {scope}
                GROUP BY device_id
            ), raw_window AS (
                SELECT raw_days.day, raw_days.device_id,
                       CASE WHEN %s AND raw_days.day = %s THEN
                            CASE WHEN seeds.kwh IS NULL THEN NULL
                                 ELSE GREATEST(raw_days.kwh - seeds.kwh, 0) END
                            ELSE raw_days.kwh END AS kwh
                FROM raw_days LEFT JOIN seeds USING (device_id)
            )
            SELECT day, CASE WHEN COUNT(kwh) = COUNT(*) THEN SUM(kwh) END FROM (
                SELECT * FROM retained
                UNION ALL
                SELECT raw_window.* FROM raw_window WHERE NOT EXISTS (
                    SELECT 1 FROM retained WHERE retained.day = raw_window.day
                      AND retained.device_id = raw_window.device_id)
            ) per_device GROUP BY day ORDER BY day
        """, params)
        return {day.isoformat(): float(value) if value is not None else None
                for day, value in self.env.cr.fetchall()}

    @staticmethod
    def _sum_meter_bills(bills):
        """Do not present missing meter readings as a fully known zero bill."""
        totals = {}
        for key in ('saved', 'payable', 'today_saved', 'today_payable', 'without_solar', 'bill_subtotal', 'bill_tax'):
            values = [bill[key] for bill in bills]
            totals[key] = sum(values) if values and all(v is not None for v in values) else None
        totals['billing_days'] = min((bill['billing_days'] for bill in bills), default=0)
        totals['meter_count'] = len(bills)
        return totals

    @api.model
    def _get_total_limiter_energy(self, system_id=None):
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        sql = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(limiter_total) AS max_e FROM grid_tie_inverter
                WHERE 1=1 {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql, params)
        return float(self.env.cr.fetchone()[0] or 0)

    @api.model
    def _get_total_pv_energy(self, system_id=None):
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        sql_sum = f"""
            SELECT COALESCE(SUM(latest), 0) FROM (
                SELECT DISTINCT ON (device_id) device_id, total_kwh_end AS latest
                FROM charge_power_summary
                WHERE bucket_type = 'hour' {sys_filter}
                ORDER BY device_id, bucket_start DESC
            ) t
        """
        execute_telemetry_read(self.env, sql_sum, params)
        val = float(self.env.cr.fetchone()[0] or 0)
        if val > 0:
            return val
        sql_raw = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(total_kwh) AS max_e FROM charge_power
                WHERE 1=1 {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql_raw, params)
        return float(self.env.cr.fetchone()[0] or 0)

    @api.model
    def _get_today_pv_energy(self, system_id=None):
        """Năng lượng PV sản xuất hôm nay (charge_power.today_kwh)."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)
        sql = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(today_kwh) AS max_e FROM charge_power
                WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                      = timezone('{tz}', NOW())::date
                      {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql, params)
        return float(self.env.cr.fetchone()[0] or 0)

    @api.model
    def _get_today_grid_export(self, system_id=None):
        """Năng lượng xuất lưới hôm nay (grid_tie_inverter.energy_today)."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)
        sql = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(energy_today) AS max_e FROM grid_tie_inverter
                WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                      = timezone('{tz}', NOW())::date
                      {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql, params)
        return float(self.env.cr.fetchone()[0] or 0)

    @api.model
    def _get_today_grid_import(self, system_id=None):
        """Năng lượng lấy từ lưới hôm nay (grid_tie_inverter.limiter_today)."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)
        sql = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(limiter_today) AS max_e FROM grid_tie_inverter
                WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                      = timezone('{tz}', NOW())::date
                      {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql, params)
        return float(self.env.cr.fetchone()[0] or 0)

    @api.model
    def _get_peak_power_time(self, system_id=None):
        """Giờ sản xuất công suất cao nhất hôm nay."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)
        sql = f"""
            SELECT EXTRACT(HOUR FROM timezone('{tz}', record_date AT TIME ZONE 'UTC')) AS hour,
                   MAX({_raw_peak("output_power")}) AS max_w
            FROM grid_tie_inverter
            WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                  = timezone('{tz}', NOW())::date {sys_filter}
            GROUP BY hour ORDER BY max_w DESC LIMIT 1
        """
        execute_telemetry_read(self.env, sql, params)
        row = self.env.cr.fetchone()
        if row:
            return {'hour': int(row[0]), 'power_w': round(float(row[1] or 0), 0)}
        return {'hour': None, 'power_w': 0}

    @api.model
    def _get_today_power_peak(self, metric, system_id=None):
        """Peak of complete device totals, using samples within ten seconds.

        PV is V*I on the same MPPT row. Load is inverter AC + grid import,
        an estimate with the same meaning as the dashboard's load flow.
        Keep raw observation times rather than hourly averages or device maxima.
        """
        table, kind, expression = {
            'pv': ('charge_power', 'charge_power', RAW_PV_POWER),
            'load': ('grid_tie_inverter', 'grid_tie_inverter', 'output_power + limiter_power'),
        }[metric]
        self.env.flush_all()
        scope = ' AND d.system_id = %s' if system_id else ''
        execute_telemetry_read(self.env, f"""
            SELECT d.id FROM smartsolar_device d
              JOIN smartsolar_system s ON s.id = d.system_id
             WHERE d.active AND s.active AND d.device_type = %s {scope}
        """, [kind] + ([int(system_id)] if system_id else []))
        devices = [row[0] for row in self.env.cr.fetchall()]
        if not devices:
            return {'time': None, 'power_w': None}
        observed_at = 'r.record_date'
        if len(devices) == 1:
            peak_metric = 'pv_input_w' if metric == 'pv' else 'load_power'
            observed_at = (f"COALESCE((sample_window->'metrics'->'{peak_metric}'->'statistics'->>'max_at')"
                           "::timestamp, r.record_date)")
            expression = (f"COALESCE((sample_window->'metrics'->'{peak_metric}'->'statistics'->>'max')"
                          f"::double precision, {expression})")
        tz = self._get_safe_timezone(system_id)
        samples_sql = f"""
            WITH bounds AS (
                SELECT timezone('UTC', timezone('{tz}',
                           date_trunc('day', timezone('{tz}', NOW())))) AS start_at,
                       NOW() AT TIME ZONE 'UTC' AS end_at
            ), samples AS (
                SELECT r.id, r.device_id, {observed_at} AS record_date, {expression} AS watts
                  FROM {table} r CROSS JOIN bounds b
                 WHERE r.device_id = ANY(%s)
                   AND r.record_date >= b.start_at AND r.record_date <= b.end_at
            )
        """
        if len(devices) == 1:
            # Deduplicate before testing for NULL: the latest id supersedes
            # earlier observations even when its measurement is missing.
            execute_telemetry_read(self.env, samples_sql + """
                SELECT record_date, watts
                  FROM (
                    SELECT DISTINCT ON (record_date) record_date, watts
                      FROM samples ORDER BY record_date, id DESC
                  ) latest
                 WHERE watts IS NOT NULL
                 ORDER BY watts DESC, record_date LIMIT 1
            """, [devices])
            at, watts = self.env.cr.fetchone() or (None, None)
        else:
            execute_telemetry_read(self.env, samples_sql + """
                SELECT device_id, record_date, watts FROM samples ORDER BY record_date, id
            """, [devices])
            at, watts = self._peak_from_observations(self.env.cr.fetchall(), len(devices))
        return {
            'time': _to_local(at, self._get_system_timezone(system_id)).strftime('%H:%M:%S') if at else None,
            'power_w': round(float(watts), 0) if watts is not None else None,
        }

    @staticmethod
    def _peak_from_observations(rows, device_count):
        """Sweep chronological samples, retaining the latest row per device.

        Evaluate once per timestamp, after duplicate rows, with the same inclusive
        ten-second freshness window and earliest-tie rule as the SQL calculation.
        """
        latest = {}
        best_at, best_watts = None, None
        for at, samples in groupby(rows, key=lambda row: row[1]):
            for device, observed_at, watts in samples:
                latest[device] = (observed_at, watts)
            cutoff = at - timedelta(seconds=10)
            values = [watts for observed_at, watts in latest.values()
                      if observed_at >= cutoff and watts is not None]
            if len(values) == device_count and device_count:
                watts = sum(values)
                if best_watts is None or watts > best_watts:
                    best_at, best_watts = at, watts
        return best_at, best_watts

    @api.model
    def get_performance_alert(self, system_id=None):
        """So sánh sản lượng hôm nay vs trung bình 7 ngày gần nhất cùng khoảng giờ."""
        params_today = []
        params_avg = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params_today.append(int(system_id))
            params_avg.append(int(system_id))
        tz = self._get_safe_timezone(system_id)

        # Sản lượng hôm nay
        sql_today = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(energy_today) AS max_e FROM grid_tie_inverter
                WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                      = timezone('{tz}', NOW())::date
                      {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql_today, params_today)
        today_kwh = float(self.env.cr.fetchone()[0] or 0)

        # Trung bình 7 ngày gần nhất (cùng khoảng giờ trong ngày — dùng SQL để tránh UTC edge cases)
        sql_avg = f"""
            SELECT COALESCE(AVG(daily_e), 0) FROM (
                SELECT timezone('{tz}', record_date AT TIME ZONE 'UTC')::date AS d,
                       MAX(energy_today) AS daily_e
                FROM grid_tie_inverter
                WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                      BETWEEN timezone('{tz}', NOW())::date - 8
                          AND timezone('{tz}', NOW())::date - 1
                  AND timezone('{tz}', record_date AT TIME ZONE 'UTC')::time <=
                      timezone('{tz}', NOW())::time
                  {sys_filter}
                GROUP BY d, device_id
            ) t
        """
        execute_telemetry_read(self.env, sql_avg, params_avg)
        avg_kwh = float(self.env.cr.fetchone()[0] or 0)

        if avg_kwh > 0:
            deviation_pct = round((today_kwh - avg_kwh) / avg_kwh * 100, 1)
        else:
            deviation_pct = 0.0

        return {
            'alert': deviation_pct < -20,
            'today_kwh': round(today_kwh, 3),
            'avg_kwh': round(avg_kwh, 3),
            'deviation_pct': deviation_pct,
        }

    @api.model
    def get_heatmap_data(self, system_id=None):
        """Ma trận 24h × 30 ngày cho các luồng công suất chính."""
        end = self.env.context.get('smartsolar_dashboard_end_at') or fields.Datetime.now()
        params = [end - timedelta(days=30), end]
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)

        queries = {
            'grid_out': f"""
                SELECT
                    timezone('{tz}', record_date AT TIME ZONE 'UTC')::date AS day,
                    EXTRACT(HOUR FROM timezone('{tz}', record_date AT TIME ZONE 'UTC'))::int AS hour,
                    AVG(output_power) AS avg_w
                FROM grid_tie_inverter
                WHERE record_date >= %s AND record_date < %s {sys_filter}
                GROUP BY day, hour ORDER BY day, hour
            """,
            'pv_input': f"""
                SELECT
                    timezone('{tz}', record_date AT TIME ZONE 'UTC')::date AS day,
                    EXTRACT(HOUR FROM timezone('{tz}', record_date AT TIME ZONE 'UTC'))::int AS hour,
                    AVG({RAW_PV_POWER}) AS avg_w
                FROM charge_power
                WHERE record_date >= %s AND record_date < %s {sys_filter}
                GROUP BY day, hour ORDER BY day, hour
            """,
            'total_load': f"""
                SELECT
                    timezone('{tz}', record_date AT TIME ZONE 'UTC')::date AS day,
                    EXTRACT(HOUR FROM timezone('{tz}', record_date AT TIME ZONE 'UTC'))::int AS hour,
                    AVG(COALESCE(output_power, 0) + COALESCE(limiter_power, 0)) AS avg_w
                FROM grid_tie_inverter
                WHERE record_date >= %s AND record_date < %s {sys_filter}
                GROUP BY day, hour ORDER BY day, hour
            """,
        }

        data_maps = {}
        days_set = set()
        for metric, sql in queries.items():
            execute_telemetry_read(self.env, sql, params)
            data_map = defaultdict(dict)
            for day, hour, avg_w in self.env.cr.fetchall():
                key = day.strftime('%Y-%m-%d') if hasattr(day, 'strftime') else str(day)
                data_map[key][int(hour)] = round(float(avg_w or 0), 1)
                days_set.add(key)
            data_maps[metric] = data_map

        days = sorted(days_set)
        hours = list(range(24))
        series = {}
        for metric, data_map in data_maps.items():
            values = [[data_map[d].get(h, 0) for h in hours] for d in days]
            max_val = max((v for row in values for v in row), default=1) or 1
            series[metric] = {
                'values': values,
                'max_val': round(max_val, 1),
            }

        default_series = series['grid_out']
        return {
            'days': days,
            'hours': hours,
            'values': default_series['values'],
            'max_val': default_series['max_val'],
            'series': series,
        }

    @api.model
    def get_monthly_comparison(self, system_id=None):
        """So sánh sản lượng hòa lưới tháng năm nay vs năm trước — hệ hybrid: chỉ GTI."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)

        sql = f"""
            SELECT
                DATE_TRUNC(
                    'month', timezone('{tz}', bucket_start AT TIME ZONE 'UTC')
                ) AS month,
                SUM(energy_kwh) AS total
            FROM grid_tie_inverter_summary
            WHERE bucket_type = 'day'
              AND bucket_start >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '2 years'
              {sys_filter}
            GROUP BY month ORDER BY month
        """
        execute_telemetry_read(self.env, sql, params)
        rows = list(self.env.cr.fetchall())

        now = _to_local(fields.Datetime.now(), self._get_system_timezone(system_id))
        this_year = {}
        last_year = {}
        for month, total in rows:
            if hasattr(month, 'year'):
                label = month.strftime('%m/%Y')
                if month.year == now.year:
                    this_year[month.month] = round(float(total or 0), 3)
                elif month.year == now.year - 1:
                    last_year[month.month] = round(float(total or 0), 3)

        months = list(range(1, 13))
        labels = [f'T{m}' for m in months]
        return {
            'labels': labels,
            'this_year': [this_year.get(m, 0) for m in months],
            'last_year': [last_year.get(m, 0) for m in months],
            'this_year_label': str(now.year),
            'last_year_label': str(now.year - 1),
        }

    @api.model
    def _get_current_total_power(self, system_id=None):
        """Tổng công suất hiện tại:
        - GTI output_power: công suất hòa lưới hiện tại
        Hệ thống hybrid: PV → MPPT → Pin → GTI → Lưới
        Công suất thực tế ra lưới chỉ lấy từ GTI output_power.
        MPPT pv_input không tính ở đây vì đó là điện vào pin, chưa ra lưới.
        """
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        sql_gti = f"""
            SELECT COALESCE(SUM(output_power), 0) FROM (
                SELECT DISTINCT ON (device_id) device_id, output_power
                FROM grid_tie_inverter
                WHERE record_date >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '10 minutes' {sys_filter}
                ORDER BY device_id, record_date DESC
            ) t
        """
        execute_telemetry_read(self.env, sql_gti, params)
        gti_total = self.env.cr.fetchone()[0] or 0
        return float(gti_total)

    @api.model
    def _get_today_energy(self, system_id=None):
        """Sản lượng hôm nay — hệ hybrid: chỉ tính GTI energy_today (kWh hòa lưới).
        MPPT today_kwh là điện PV sạc vào pin, không phải sản lượng cuối cùng ra lưới."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        tz = self._get_safe_timezone(system_id)
        sql_gti = f"""
            SELECT COALESCE(SUM(max_e), 0) FROM (
                SELECT MAX(energy_today) AS max_e FROM grid_tie_inverter
                WHERE timezone('{tz}', record_date AT TIME ZONE 'UTC')::date
                      = timezone('{tz}', NOW())::date
                      {sys_filter} GROUP BY device_id
            ) t
        """
        execute_telemetry_read(self.env, sql_gti, params)
        gti = self.env.cr.fetchone()[0] or 0
        return float(gti)

    @api.model
    def _get_total_energy(self, system_id=None):
        """Tổng năng lượng hòa lưới — hệ hybrid: chỉ tính GTI energy_total."""
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        sql_gti = f"""
            SELECT COALESCE(SUM(latest), 0) FROM (
                SELECT DISTINCT ON (device_id) device_id, energy_total_end AS latest
                FROM grid_tie_inverter_summary
                WHERE bucket_type = 'hour' {sys_filter}
                ORDER BY device_id, bucket_start DESC
            ) t
        """
        execute_telemetry_read(self.env, sql_gti, params)
        gti = self.env.cr.fetchone()[0] or 0
        if gti == 0:
            return self._get_total_energy_from_raw(system_id)
        return float(gti)

    @api.model
    def _get_total_energy_from_raw(self, system_id=None):
        params = []
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params.append(int(system_id))
        sql_gti = f"SELECT COALESCE(SUM(max_e), 0) FROM (SELECT MAX(energy_total) AS max_e FROM grid_tie_inverter WHERE 1=1 {sys_filter} GROUP BY device_id) t"
        execute_telemetry_read(self.env, sql_gti, params)
        return float(self.env.cr.fetchone()[0] or 0)

    def _read_chart_rows(self, kind, cfg, start, end, system_id=None, device_ids=None):
        """Legacy standalone readers; dashboard requests can share their source scans."""
        source = 'raw' if cfg.get('source', 'raw') == 'raw' else 'summary'
        builder = getattr(self, f'_build_{kind}_{source}_sql')
        args = (cfg, start, end, system_id)
        sql, params = builder(*args) if kind == 'temperature' else builder(*args, device_ids)
        execute_telemetry_read(self.env, sql, params)
        return list(self.env.cr.fetchall())

    # ------------------------------------------------------------------
    # Charge Power series
    # ------------------------------------------------------------------
    @api.model
    def get_charge_power_series(self, time_range='24h', system_id=None, device_ids=None):
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        rows = self._read_chart_rows('charge_power', cfg, date_from, date_to, system_id, device_ids)
        if cfg['source'] != 'raw':
            for raw_cfg, edge_from, edge_to in self._summary_edge_ranges(
                    cfg, date_from, date_to, system_id):
                rows.extend(self._read_chart_rows(
                    'charge_power', raw_cfg, edge_from, edge_to, system_id, device_ids))
            rows = self._merge_rows(rows)
        timezone_name = self._get_system_timezone(system_id)
        return {
            'labels': [_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S') if r[0] else '' for r in rows],
            'avg_power': [round(float(r[1] or 0), 2) for r in rows],
            'max_power': [round(float(r[2] or 0), 2) for r in rows],
            'pv_voltage': [round(float(r[3] or 0), 2) for r in rows],
            'bat_voltage': [round(float(r[4] or 0), 2) for r in rows],
            'pv_current': [round(float(r[5] or 0), 2) for r in rows],
            'bat_current': [round(float(r[6] or 0), 2) for r in rows],
            'temperature': [round(float(r[7] or 0), 2) for r in rows],
            'pv_input_power': [round(float(r[3] or 0) * float(r[5] or 0), 2) for r in rows],
            'time_range': time_range,
            'bucket': cfg['bucket'],
            'source': cfg['source'],
        }

    def _build_charge_power_raw_sql(self, cfg, date_from, date_to, system_id, device_ids):
        params = [date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   AVG(charge_power), MAX({_raw_peak("charge_power")}),
                   AVG(pv_voltage), AVG(bat_voltage),
                   AVG(pv_current), AVG(bat_current),
                   AVG(temperature)
            FROM charge_power
            WHERE record_date >= %s AND record_date < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    def _build_charge_power_summary_sql(self, cfg, date_from, date_to, system_id, device_ids):
        bucket_type = 'hour' if cfg['source'] == 'hourly' else 'day'
        params = [bucket_type, date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   SUM(charge_power_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   MAX(charge_power_max),
                   SUM(pv_voltage_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(bat_voltage_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(pv_current_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(bat_current_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(temperature_avg * sample_count) / NULLIF(SUM(sample_count), 0)
            FROM charge_power_summary
            WHERE bucket_type = %s AND bucket_start >= %s AND bucket_start < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    # ------------------------------------------------------------------
    # Grid Tie Inverter series
    # ------------------------------------------------------------------
    @api.model
    def get_grid_tie_series(self, time_range='24h', system_id=None, device_ids=None):
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        rows = self._read_chart_rows('grid_tie', cfg, date_from, date_to, system_id, device_ids)
        if cfg['source'] != 'raw':
            for raw_cfg, edge_from, edge_to in self._summary_edge_ranges(
                    cfg, date_from, date_to, system_id):
                rows.extend(self._read_chart_rows(
                    'grid_tie', raw_cfg, edge_from, edge_to, system_id, device_ids))
            rows = self._merge_rows(rows)
        timezone_name = self._get_system_timezone(system_id)
        return {
            'labels': [_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S') if r[0] else '' for r in rows],
            'output_power': [round(float(r[1] or 0), 2) for r in rows],
            'max_power': [round(float(r[2] or 0), 2) for r in rows],
            'total_power': [round(float(r[3] or 0), 2) for r in rows],
            'ac_voltage': [round(float(r[4] or 0), 2) for r in rows],
            'dc_voltage': [round(float(r[5] or 0), 2) for r in rows],
            'temperature': [round(float(r[6] or 0), 2) for r in rows],
            'limiter_power': [round(float(r[7] or 0), 2) for r in rows],
            'time_range': time_range,
            'bucket': cfg['bucket'],
            'source': cfg['source'],
        }

    def _build_grid_tie_raw_sql(self, cfg, date_from, date_to, system_id, device_ids):
        params = [date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   AVG(output_power), MAX({_raw_peak("output_power")}),
                   AVG(total_power),
                   AVG(ac_voltage), AVG(dc_voltage),
                   AVG(temperature), AVG(limiter_power)
            FROM grid_tie_inverter
            WHERE record_date >= %s AND record_date < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    def _build_grid_tie_summary_sql(self, cfg, date_from, date_to, system_id, device_ids):
        bucket_type = 'hour' if cfg['source'] == 'hourly' else 'day'
        params = [bucket_type, date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   SUM(output_power_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   MAX(output_power_max),
                   SUM(total_power_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(ac_voltage_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(dc_voltage_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(temperature_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   SUM(limiter_power_avg * sample_count) / NULLIF(SUM(sample_count), 0)
            FROM grid_tie_inverter_summary
            WHERE bucket_type = %s AND bucket_start >= %s AND bucket_start < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    # ------------------------------------------------------------------
    # Battery series
    # ------------------------------------------------------------------
    @api.model
    def get_battery_flow_series(self, time_range='24h', system_id=None):
        """Signed net battery estimate from matched raw DC/AC observations.

        Multiply V and I on the same raw row, then subtract nearby inverter AC.
        Require a sample from every configured active device within ten seconds.
        Retained averages cannot reconstruct V*I or cross-device timing: never
        manufacture net battery history from those averages after raw expiry.
        """
        self.env.flush_all()
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        bucket = cfg['truncate_expr'].replace('bucket_start', 'record_date')
        if cfg['source'] == 'hourly':
            bucket = "date_trunc('hour', record_date)"
        elif cfg['source'] == 'daily' and cfg['bucket'] == 'day':
            tz = self._get_safe_timezone(system_id)
            bucket = "timezone('UTC', timezone('{tz}', date_trunc('day', timezone('{tz}', record_date AT TIME ZONE 'UTC'))))".format(tz=tz)
        scope = ' AND system_id = %s' if system_id else ''
        params = ([int(system_id)] if system_id else []) + [date_from, date_to]
        sql = """
            WITH devices AS (
                SELECT system_id,
                       ARRAY_AGG(id) FILTER (WHERE device_type='charge_power') AS chargers,
                       ARRAY_AGG(id) FILTER (WHERE device_type='grid_tie_inverter') AS inverters
                  FROM smartsolar_device WHERE active {scope} GROUP BY system_id
            ), anchors AS (
                SELECT DISTINCT c.system_id, c.record_date
                  FROM charge_power c JOIN devices d ON d.system_id=c.system_id
                 WHERE c.device_id=ANY(d.chargers) AND c.record_date >= %s AND c.record_date < %s
            ), paired AS (
                SELECT a.system_id, a.record_date,
                       CASE WHEN cp.n=cardinality(d.chargers) THEN cp.pv END AS pv,
                       CASE WHEN cp.n=cardinality(d.chargers) THEN cp.dc END AS dc,
                       CASE WHEN cp.n=cardinality(d.chargers) AND gt.n=cardinality(d.inverters)
                            THEN cp.dc-gt.ac END AS net,
                       CASE WHEN cp.n=1 AND cardinality(d.chargers)=1 AND gt.n=cardinality(d.inverters)
                            THEN (cp.dc-gt.ac)/NULLIF(cp.voltage,0) END AS net_current,
                       GREATEST(cp.skew,gt.skew) AS skew
                  FROM anchors a JOIN devices d ON d.system_id=a.system_id
                  LEFT JOIN LATERAL (
                    SELECT COUNT(dc) AS n, SUM(dc) AS dc, SUM(pv) AS pv,
                           AVG(voltage) AS voltage, MAX(skew) AS skew FROM (
                        SELECT DISTINCT ON (device_id) {RAW_BATTERY_POWER} AS dc,
                               {RAW_PV_POWER} AS pv, bat_voltage AS voltage,
                               ABS(EXTRACT(EPOCH FROM(record_date-a.record_date))) AS skew
                          FROM charge_power WHERE device_id=ANY(d.chargers)
                           AND bat_voltage > 0
                           AND record_date BETWEEN a.record_date-INTERVAL '10 seconds' AND a.record_date+INTERVAL '10 seconds'
                      ORDER BY device_id, ABS(EXTRACT(EPOCH FROM(record_date-a.record_date))), id DESC
                    ) observations
                  ) cp ON TRUE
                  LEFT JOIN LATERAL (
                    SELECT COUNT(output_power) AS n, SUM(output_power) AS ac, MAX(skew) AS skew FROM (
                        SELECT DISTINCT ON (device_id) output_power,
                               ABS(EXTRACT(EPOCH FROM(record_date-a.record_date))) AS skew
                          FROM grid_tie_inverter WHERE device_id=ANY(d.inverters)
                           AND record_date BETWEEN a.record_date-INTERVAL '10 seconds' AND a.record_date+INTERVAL '10 seconds'
                      ORDER BY device_id, ABS(EXTRACT(EPOCH FROM(record_date-a.record_date))), id DESC
                    ) observations
                  ) gt ON TRUE
            ), per_system AS (
                SELECT {bucket} AS bucket, system_id, AVG(pv) AS pv, AVG(dc) AS dc,
                       AVG(net) AS net, AVG(net_current) AS net_current,
                       COUNT(net) AS paired_count, COUNT(*) AS sample_count, MAX(skew) AS skew
                  FROM paired GROUP BY {bucket},system_id
            )
            SELECT bucket,
                   CASE WHEN COUNT(pv)=COUNT(*) THEN SUM(pv) END,
                   CASE WHEN COUNT(dc)=COUNT(*) THEN SUM(dc) END,
                   CASE WHEN COUNT(net)=COUNT(*) THEN SUM(net) END,
                   CASE WHEN COUNT(*)=1 THEN MAX(net_current) END,
                   SUM(paired_count), SUM(sample_count), MAX(skew)
              FROM per_system GROUP BY bucket ORDER BY bucket
        """.format(scope=scope, bucket=bucket, RAW_BATTERY_POWER=RAW_BATTERY_POWER, RAW_PV_POWER=RAW_PV_POWER)
        execute_telemetry_read(self.env, sql, params)
        rows = self.env.cr.fetchall()
        number = lambda value: round(float(value), 3) if value is not None else None
        tz = self._get_system_timezone(system_id)
        return {
            'labels': [_to_local(row[0],tz).strftime('%Y-%m-%d %H:%M:%S') for row in rows],
            'pv_input_power': [number(row[1]) for row in rows],
            'mppt_output_power': [number(row[2]) for row in rows],
            'net_power': [number(row[3]) for row in rows],
            'net_current': [number(row[4]) for row in rows],
            'paired_count': [int(row[5]) for row in rows],
            'sample_count': [int(row[6]) for row in rows],
            'max_skew_seconds': [number(row[7]) for row in rows],
            'estimated': True, 'source': 'matched_raw', 'max_pair_gap_seconds': 10,
            'time_range': time_range, 'bucket': cfg['bucket'],
            'note': 'Ước tính V×I đầu ra MPPT trừ AC OUT, chưa đối chiếu BMS/chưa trừ tổn hao inverter. '
                    'Chỉ gộp mẫu đủ các thiết bị trong ±10 giây; không dựng dữ liệu từ summary trung bình. '
                    'Dòng ròng chỉ có khi phạm vi gồm một hệ thống và một MPPT.'}

    @api.model
    def get_battery_series(self, time_range='24h', system_id=None, device_ids=None):
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        if cfg['source'] == 'raw':
            sql, params = self._build_battery_raw_sql(cfg, date_from, date_to, system_id, device_ids)
        else:
            sql, params = self._build_battery_summary_sql(cfg, date_from, date_to, system_id, device_ids)
        execute_telemetry_read(self.env, sql, params)
        rows = list(self.env.cr.fetchall())
        if cfg['source'] != 'raw':
            for raw_cfg, edge_from, edge_to in self._summary_edge_ranges(
                    cfg, date_from, date_to, system_id):
                edge_sql, edge_params = self._build_battery_raw_sql(
                    raw_cfg, edge_from, edge_to, system_id, device_ids)
                execute_telemetry_read(self.env, edge_sql, edge_params)
                rows.extend(self.env.cr.fetchall())
            rows = self._merge_rows(rows)
        timezone_name = self._get_system_timezone(system_id)
        return {
            'labels': [_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S') if r[0] else '' for r in rows],
            'bat_voltage': [round(float(r[1] or 0), 2) for r in rows],
            'bat_voltage_min': [round(float(r[2] or 0), 2) for r in rows],
            'bat_current': [round(float(r[3] or 0), 2) for r in rows],
            'time_range': time_range,
            'bucket': cfg['bucket'],
            'source': cfg['source'],
        }

    def _build_battery_raw_sql(self, cfg, date_from, date_to, system_id, device_ids):
        params = [date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   AVG(bat_voltage), MIN(NULLIF(bat_voltage, 0)), AVG(bat_current)
            FROM charge_power
            WHERE record_date >= %s AND record_date < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    def _build_battery_summary_sql(self, cfg, date_from, date_to, system_id, device_ids):
        bucket_type = 'hour' if cfg['source'] == 'hourly' else 'day'
        params = [bucket_type, date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   SUM(bat_voltage_avg * sample_count) / NULLIF(SUM(sample_count), 0),
                   MIN(NULLIF(bat_voltage_min, 0)),
                   SUM(bat_current_avg * sample_count) / NULLIF(SUM(sample_count), 0)
            FROM charge_power_summary
            WHERE bucket_type = %s AND bucket_start >= %s AND bucket_start < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    # ------------------------------------------------------------------
    # PV Efficiency series
    # ------------------------------------------------------------------
    @api.model
    def get_pv_efficiency_series(self, time_range='24h', system_id=None, device_ids=None, balance=None):
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        rows = self._read_chart_rows('pv_efficiency', cfg, date_from, date_to, system_id, device_ids)
        if cfg['source'] != 'raw':
            for raw_cfg, edge_from, edge_to in self._summary_edge_ranges(
                    cfg, date_from, date_to, system_id):
                rows.extend(self._read_chart_rows(
                    'pv_efficiency', raw_cfg, edge_from, edge_to, system_id, device_ids))
            rows = self._merge_rows(rows)
        if balance is None:
            balance = self.get_battery_flow_series(time_range, system_id)
        outputs = dict(zip(balance['labels'], balance['mppt_output_power']))
        if device_ids:
            # A controller subset must not be compared with whole-system output.
            outputs = {_to_local(row[0], self._get_system_timezone(system_id)).strftime('%Y-%m-%d %H:%M:%S'):
                       float(row[2]) if row[2] is not None else None for row in rows}
        timezone_name = self._get_system_timezone(system_id)
        return {
            'labels': [_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S') if r[0] else '' for r in rows],
            'pv_input_power': [round(float(r[1] or 0), 2) for r in rows],
            # Compatibility key denotes controller DC output, not PV input.
            'charge_power': [outputs.get(_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S')) for r in rows],
            'efficiency': [round(outputs[_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S')] / float(r[1]) * 100, 1)
                           if float(r[1] or 0) > 0 and outputs.get(_to_local(r[0], timezone_name).strftime('%Y-%m-%d %H:%M:%S')) is not None
                           else None for r in rows],
            'estimated': True,
            'time_range': time_range,
            'bucket': cfg['bucket'],
            'source': cfg['source'],
        }

    def _build_pv_efficiency_raw_sql(self, cfg, date_from, date_to, system_id, device_ids):
        params = [date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   AVG({RAW_PV_POWER}) AS pv_input,
                   AVG({RAW_BATTERY_POWER}) AS charge_pwr,
                   CASE WHEN AVG({RAW_PV_POWER}) > 0
                        THEN AVG({RAW_BATTERY_POWER}) / AVG({RAW_PV_POWER}) * 100
                        ELSE NULL END AS efficiency
            FROM charge_power
            WHERE record_date >= %s AND record_date < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    def _build_pv_efficiency_summary_sql(self, cfg, date_from, date_to, system_id, device_ids):
        bucket_type = 'hour' if cfg['source'] == 'hourly' else 'day'
        params = [bucket_type, date_from, date_to]
        filters = ''
        if system_id:
            filters += ' AND system_id = %s'
            params.append(int(system_id))
        if device_ids:
            filters += ' AND device_id = ANY(%s)'
            params.append([int(d) for d in device_ids])
        sql = f"""
            SELECT {cfg['truncate_expr']} AS bucket,
                   SUM(pv_input_power_avg * sample_count) / NULLIF(SUM(sample_count), 0) AS pv_input,
                   NULL::numeric AS charge_pwr,
                   NULL::numeric AS efficiency
            FROM charge_power_summary
            WHERE bucket_type = %s AND bucket_start >= %s AND bucket_start < %s {filters}
            GROUP BY bucket ORDER BY bucket
        """
        return sql, params

    # ------------------------------------------------------------------
    # Energy comparison
    # ------------------------------------------------------------------
    @api.model
    def _get_chart_energy_comparison(self, time_range, system_id=None, daily_cache=None, end_at=None):
        """Chart-only buckets; billing and lifetime readers retain daily semantics."""
        cfg, start, end = self._resolve_time_range(time_range, system_id)
        if end_at is not None:
            start += end_at - end
            end = end_at
        minutes = {'2min': 1, '1h': 5, '6h': 30, '12h': 60, '24h': 60}.get(time_range)
        if minutes is None:
            result = self.get_energy_comparison(time_range, system_id, daily_cache,
                                                end_at=end, date_bounds=(start, end))
            return dict(result, bucket='day', period_label='Mỗi cột 1 ngày')

        tz = self._get_system_timezone(system_id)
        local_start = _to_local(start, tz)
        axis_end = end
        if time_range == '24h':
            local_start = _to_local(end, tz).replace(hour=0, minute=0, second=0, microsecond=0)
            start = local_start.astimezone(timezone.utc).replace(tzinfo=None)
            axis_end = (local_start + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
        local_start = local_start.replace(minute=(local_start.minute // minutes) * minutes,
                                          second=0, microsecond=0)
        cursor = local_start.astimezone(timezone.utc).replace(tzinfo=None)
        step = timedelta(minutes=minutes)
        result = {key: [] for key in ('labels', 'inverter_kwh', 'grid_kwh', 'total_kwh',
                                      'pv_kwh', 'estimated', 'notes', 'coverage_pct')}
        while cursor < axis_end:
            right = min(cursor + step, axis_end)
            left, cutoff = max(cursor, start), min(right, end)
            inverter = grid = pv = None
            flow = {}
            if left < cutoff:
                bucket_cfg = dict(cfg, delta=(cutoff - left).total_seconds())
                flow = self._energy_distribution_for_range(bucket_cfg, left, cutoff, system_id, time_range)
                if flow['available']:
                    inverter, grid = flow['data']
                pv_days = self._get_daily_pv_energy(left, cutoff, system_id)
                if pv_days and all(value is not None for value in pv_days.values()):
                    pv = sum(pv_days.values())
            result['labels'].append(_to_local(cursor, tz).strftime('%Y-%m-%d %H:%M'))
            result['inverter_kwh'].append(round(inverter, 6) if inverter is not None else None)
            result['grid_kwh'].append(round(grid, 6) if grid is not None else None)
            result['total_kwh'].append(round(inverter + grid, 6)
                                       if inverter is not None and grid is not None else None)
            result['pv_kwh'].append(round(pv, 6) if pv is not None else None)
            result['estimated'].append(flow.get('estimated', False))
            result['notes'].append(flow.get('note'))
            result['coverage_pct'].append(flow.get('coverage_pct'))
            cursor = right
        result.update(energy_kwh=result['inverter_kwh'], source='bucket_distribution',
                      bucket='hour' if minutes == 60 else 'minute',
                      period_label=('Hôm nay · 00:00–23:59 · Mỗi cột 1 giờ' if time_range == '24h'
                                    else f'Mỗi cột {minutes} phút'))
        return result

    @api.model
    def get_energy_chart(self, time_range='day', system_id=None):
        """Return the independently selected energy chart in local calendar time."""
        short_ranges = {
            'realtime': (600, 30), '1h': (3600, 300),
            '6h': (21600, 900), '12h': (43200, 1800),
        }
        day_ranges = {'day': 0, 'yesterday': -1}
        if time_range not in (*short_ranges, *day_ranges, '1week', '1month', '1year'):
            raise ValueError('Unsupported energy chart range')

        end = fields.Datetime.now()
        local_now = _to_local(end, self._get_system_timezone(system_id))
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)

        def utc(local):
            return local.astimezone(timezone.utc).replace(tzinfo=None)

        keys = ('inverter_kwh', 'grid_kwh', 'pv_kwh')
        result = {key: [] for key in ('labels', *keys, 'total_kwh')}

        def append(label, inverter=None, grid=None, pv=None):
            result['labels'].append(label)
            for key, value in zip(keys, (inverter, grid, pv)):
                result[key].append(value)
            total = round(inverter + grid, 6) if inverter is not None and grid is not None else None
            result['total_kwh'].append(total)

        if time_range in day_ranges or time_range in short_ranges:
            if time_range in day_ranges:
                day_start = midnight + timedelta(days=day_ranges[time_range])
                start = utc(day_start)
                stop = utc(day_start + timedelta(days=1))
                step = timedelta(hours=1)
            else:
                duration, seconds = short_ranges[time_range]
                start = end - timedelta(seconds=duration)
                stop = end
                step = timedelta(seconds=seconds)
            while start < stop:
                right = min(start + step, stop)
                label = _to_local(start, str(local_now.tzinfo)).strftime(
                    '%H:%M:%S' if time_range == 'realtime' else '%H:%M')
                if start >= end:
                    append(label)
                else:
                    cutoff = min(right, end)
                    cfg = {'delta': (cutoff - start).total_seconds()}
                    flow = self._energy_distribution_for_range(cfg, start, cutoff, system_id, time_range)
                    pv = list(self._get_daily_pv_energy(start, cutoff, system_id).values())
                    append(label, *flow['data'],
                           round(sum(pv), 6) if pv and all(v is not None for v in pv) else None)
                start = right
            return result

        first_month = midnight.replace(day=1)
        months = [first_month]
        if time_range == '1year':
            for _index in range(11):
                months.append((months[-1] - timedelta(days=1)).replace(day=1))
            months.reverse()
        start = midnight - timedelta(days=6) if time_range == '1week' else months[0]
        reader = self.with_context(smartsolar_dashboard_read_ledger=True)
        daily = reader.get_energy_comparison(time_range, system_id, date_bounds=(utc(start), end))
        by_day = dict(zip(daily['labels'], zip(*(daily[key] for key in keys))))
        if time_range == '1year':
            by_month = defaultdict(list)
            for day, values in by_day.items():
                by_month[day[:7]].append(values)
            for month in months:
                rows = by_month[month.strftime('%Y-%m')]
                known = [[row[i] for row in rows if row[i] is not None] for i in range(len(keys))]
                append(month.strftime('%m/%Y'), *(round(sum(values), 6) if values else None for values in known))
        else:
            stop = midnight + timedelta(days=1)
            if time_range == '1month':
                stop = (first_month + timedelta(days=32)).replace(day=1)
            while start < stop:
                append(start.strftime('%d/%m'), *by_day.get(start.date().isoformat(), (None,) * len(keys)))
                start += timedelta(days=1)
        return result

    @api.model
    def get_energy_comparison(self, time_range='1week', system_id=None, daily_cache=None, end_at=None, date_bounds=None):
        """Daily consumption with the same branch validation as the flow chart."""
        cfg, start, end = self._resolve_time_range(time_range, system_id)
        self.env.flush_all()
        tz = ZoneInfo(self._get_system_timezone(system_id))
        if date_bounds is not None:
            start, end = date_bounds
            cfg = dict(cfg, delta=(end-start).total_seconds())
        elif end_at is not None:
            # One request uses one cutoff, so the current day can be reused too.
            if time_range in ('today', 'this_month'):
                midnight = end_at.replace(tzinfo=timezone.utc).astimezone(tz).replace(
                    hour=0, minute=0, second=0, microsecond=0)
                if time_range == 'this_month':
                    midnight = midnight.replace(day=1)
                start = midnight.astimezone(timezone.utc).replace(tzinfo=None)
            else:
                start += end_at - end
            end = end_at
            cfg = dict(cfg, delta=(end-start).total_seconds())
        if time_range == '1week' and date_bounds is None:
            # Seven daily columns, including the current partial day. A rolling
            # 168-hour window touches eight dates and clips the oldest day's PV
            # and consumption. Keep explicit bounds used by raw/ledger readers.
            last_day = _to_local(end - timedelta(microseconds=1), str(tz)).replace(
                hour=0, minute=0, second=0, microsecond=0)
            start = (last_day - timedelta(days=6)).astimezone(timezone.utc).replace(tzinfo=None)
            cfg = dict(cfg, delta=(end-start).total_seconds())
        if self.env.context.get('smartsolar_dashboard_read_ledger'):
            cached = self._read_energy_ledger(start, end, system_id, daily_cache)
            if cached is not None:
                return cached
        local = start.replace(tzinfo=timezone.utc).astimezone(tz).replace(
            hour=0, minute=0, second=0, microsecond=0)
        summary_days = defaultdict(list)
        domain = [('bucket_type', '=', 'day'), ('bucket_start', '>=', local.astimezone(
            timezone.utc).replace(tzinfo=None)), ('bucket_start', '<', end)]
        if system_id:
            domain.append(('system_id', '=', int(system_id)))
        for row in self.env['grid.tie.inverter.summary'].search(domain):
            summary_days[_to_local(row.bucket_start, str(tz)).date()].append(row)
        # Check freshness once for the whole range. Late raw samples or a missing
        # device must fall back to raw, rather than using a partial/stale summary.
        scope = ' AND system_id = %s' if system_id else ''
        execute_telemetry_read(self.env, f"""
            WITH samples AS (
                SELECT timezone(%s, record_date AT TIME ZONE 'UTC') AS local_at,
                       device_id, write_date
                  FROM grid_tie_inverter
                 WHERE record_date >= %s AND record_date < %s
                   AND device_id IS NOT NULL {scope}
            )
            SELECT local_at::date, device_id, COUNT(*), MAX(write_date),
                   MAX(write_date) FILTER (WHERE local_at::time < TIME '00:05:00'),
                   MAX(write_date) FILTER (WHERE local_at::time >= TIME '23:55:00')
              FROM samples GROUP BY 1, 2
        """, [str(tz), local.astimezone(timezone.utc).replace(tzinfo=None)-timedelta(seconds=300),
              end+timedelta(seconds=300)]
             + ([int(system_id)] if system_id else []))
        raw_counts, raw_writes = defaultdict(dict), defaultdict(dict)
        for day, device, count, written, first_written, last_written in self.env.cr.fetchall():
            raw_counts[day][device] = count
            for affected_day, stamp in ((day, written), (day-timedelta(days=1), first_written),
                                        (day+timedelta(days=1), last_written)):
                if stamp:
                    previous = raw_writes[affected_day].get(device)
                    raw_writes[affected_day][device] = max(previous, stamp) if previous else stamp
        expected_ids = set(self.env['smartsolar.device'].search([
            ('active', '=', True), ('device_type', '=', 'grid_tie_inverter')]
            + ([('system_id', '=', int(system_id))] if system_id else [])).ids)
        result = {key: [] for key in ('labels', 'inverter_kwh', 'grid_kwh',
                                      'total_kwh', 'estimated', 'notes', 'coverage_pct')}
        while True:
            left = local.astimezone(timezone.utc).replace(tzinfo=None)
            right = (local + timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
            if left >= end:
                break
            day_start, day_end = max(start, left), min(end, right)
            key = (system_id, str(tz), day_start, day_end)
            flow = daily_cache.get(key) if daily_cache is not None else None
            if flow is None:
                rows = summary_days[local.date()] if day_start == left and day_end == right else []
                counts = raw_counts[local.date()]
                if (all(row.bucket_start == left for row in rows)
                        and self._can_use_daily_summaries(rows, counts, raw_writes[local.date()])):
                    count = len(expected_ids | {row.device_id.id for row in rows})
                    flow = self._daily_summary_distribution(rows, (right-left).total_seconds(), count)
                elif (cfg['delta'] > TIME_RANGE_CONFIG['1month']['delta'] and not counts
                      and day_start == left and day_end == right):
                    # A full day without any raw samples cannot have a valid
                    # <=300-second segment. Avoid thousands of empty SQL calls
                    # for year ranges, while retaining explicit missing days.
                    flow = self._daily_summary_distribution([], (right-left).total_seconds())
                else:
                    day_cfg = dict(TIME_RANGE_CONFIG['24h'], delta=(day_end-day_start).total_seconds())
                    flow = self._energy_distribution_for_range(
                        day_cfg, day_start, day_end, system_id, time_range)
                if daily_cache is not None:
                    daily_cache[key] = flow
            values = flow['data'] if flow['available'] else [None, None]
            inverter, grid = [round(float(v), 3) if v is not None else None for v in values]
            result['labels'].append(local.strftime('%Y-%m-%d'))
            result['inverter_kwh'].append(inverter)
            result['grid_kwh'].append(grid)
            result['total_kwh'].append(round(inverter+grid, 3) if inverter is not None and grid is not None else None)
            result['estimated'].append(flow.get('estimated', False))
            result['notes'].append(flow.get('note'))
            result['coverage_pct'].append(flow.get('coverage_pct'))
            local += timedelta(days=1)
        # Preserve the API key used by older dashboard clients.
        result['energy_kwh'] = result['inverter_kwh']
        result['source'] = 'daily_distribution'
        pv = self._get_daily_pv_energy(start, end, system_id)
        result['pv_kwh'] = [pv.get(day) for day in result['labels']]
        return result

    @staticmethod
    def _can_use_daily_summaries(rows, raw_counts, raw_writes=None):
        if not rows or any(row.quality_version != 4 for row in rows):
            return False
        by_device = {row.device_id.id: row for row in rows}
        if any(device not in by_device or count > by_device[device].sample_count
               for device, count in raw_counts.items()):
            return False
        if raw_writes and any(device not in by_device or not by_device[device].write_date
                              or stamp > by_device[device].write_date
                              for device, stamp in raw_writes.items()):
            return False
        # Independent power integrals are equivalent to paired raw integration
        # only when both branches were finite and nonnegative on every sample.
        for row in rows:
            statistics = row.metric_statistics or {}
            power = row.power_energy or {}
            for key in ('output_power', 'grid_import_power', 'total_load_power'):
                item = statistics.get(key, {})
                if (item.get('count') != row.sample_count or item.get('min', -1) < 0
                        or key not in power):
                    return False
            covered = [power[key].get('covered_seconds', 0) for key in
                       ('output_power', 'grid_import_power', 'total_load_power')]
            if max(covered) - min(covered) > 0.001:
                return False
        return True

    def _daily_summary_distribution(self, rows, seconds, device_count=None):
        """Validate both branches together, including counter/power agreement."""
        totals, power_totals = [0.0, 0.0], [0.0, 0.0]
        covered, power_available = 0.0, bool(rows)
        trusted = bool(rows)
        for row in rows:
            if row.quality_version != 4:
                return {'data': [None, None], 'available': False,
                        'note': 'Chưa có dữ liệu điện năng được xác nhận.'}
            quality = row.counter_quality or {}
            trusted &= all(quality.get(field, {}).get('reliable')
                           for field in ('limiter_total', 'energy_total'))
            for index, value in enumerate((row.limiter_energy_kwh, row.energy_kwh)):
                totals[index] += max(0.0, value)
            power = getattr(row, 'power_energy', None) or {}
            a, b = power.get('output_power', {}), power.get('grid_import_power', {})
            paired = (a.get('value') is not None and b.get('value') is not None
                      and bool(a.get('covered_seconds'))
                      and abs(a.get('covered_seconds', 0)-b.get('covered_seconds', 0)) <= 0.001)
            power_available &= paired
            if paired:
                covered += a['covered_seconds']
                for index, item in enumerate((a, b)):
                    power_totals[index] += max(0.0, item['value'])
        denominator = seconds * (device_count if device_count is not None else len(rows))
        coverage = round(covered / denominator * 100, 2) if denominator else 0
        if trusted and power_available and coverage >= 80:
            trusted = all(abs(measured-inferred) <= max(0.002, abs(inferred)*0.5)
                          for measured, inferred in zip(totals, power_totals))
        available = trusted or power_available
        return {
            'data': [round(value, 6) for value in (totals if trusted else power_totals)]
                    if available else [None, None],
            'available': available, 'estimated': not trusted,
            'coverage_pct': None if trusted else coverage,
            'note': 'Điện năng theo công-tơ trong khoảng đã chọn.' if trusted
                    else 'Ước tính từ công suất inverter và lấy lưới trên cùng phần thời gian có dữ liệu; không ngoại suy.',
        }

    # ------------------------------------------------------------------
    # Temperature series
    # ------------------------------------------------------------------
    @api.model
    def get_temperature_series(self, time_range='24h', system_id=None):
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        rows = self._read_chart_rows('temperature', cfg, date_from, date_to, system_id)
        if cfg['source'] != 'raw':
            for raw_cfg, edge_from, edge_to in self._summary_edge_ranges(
                    cfg, date_from, date_to, system_id):
                rows.extend(self._read_chart_rows(
                    'temperature', raw_cfg, edge_from, edge_to, system_id))
            rows.sort(key=lambda row: (row[3], row[0]))
        bucket_set = OrderedDict()
        device_map = {}
        timezone_name = self._get_system_timezone(system_id)
        for r in rows:
            dev_id, dev_name, guid, bucket, avg_t, _max_t = r
            bucket_key = _to_local(bucket, timezone_name).strftime('%Y-%m-%d %H:%M:%S') if bucket else ''
            bucket_set[bucket_key] = True
            label = dev_name or guid or f'Device #{dev_id}'
            device_map.setdefault(dev_id, {'label': label, 'data': {}})
            device_map[dev_id]['data'][bucket_key] = round(float(avg_t or 0), 2)
        labels = list(bucket_set.keys())
        series = [{'label': info['label'], 'data': [info['data'].get(b, None) for b in labels]}
                  for _dev_id, info in device_map.items()]
        return {'labels': labels, 'series': series, 'source': cfg['source']}

    def _build_temperature_raw_sql(self, cfg, date_from, date_to, system_id):
        params_base = [date_from, date_to]
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params_base.append(int(system_id))
        sql = f"""
            SELECT d.id, d.name, d.device_guid,
                   {cfg['truncate_expr'].replace('record_date', 't.record_date')} AS bucket,
                   AVG(t.temperature), MAX(t.temperature)
            FROM (
                SELECT device_id, system_id, record_date, temperature FROM grid_tie_inverter
                WHERE record_date >= %s AND record_date < %s {sys_filter}
                UNION ALL
                SELECT device_id, system_id, record_date, temperature FROM charge_power
                WHERE record_date >= %s AND record_date < %s {sys_filter}
            ) t
            JOIN smartsolar_device d ON d.id = t.device_id
            GROUP BY d.id, d.name, d.device_guid, bucket ORDER BY bucket, d.id
        """
        return sql, params_base + params_base

    def _build_temperature_summary_sql(self, cfg, date_from, date_to, system_id):
        bucket_type = 'hour' if cfg['source'] == 'hourly' else 'day'
        params_base = [bucket_type, date_from, date_to]
        sys_filter = ''
        if system_id:
            sys_filter = 'AND system_id = %s'
            params_base.append(int(system_id))
        truncate = cfg['truncate_expr'].replace('bucket_start', 't.bucket_start')
        sql = f"""
            SELECT d.id, d.name, d.device_guid,
                   {truncate} AS bucket,
                   SUM(t.temperature_avg * t.sample_count)
                       / NULLIF(SUM(t.sample_count), 0),
                   MAX(t.temperature_max)
            FROM (
                SELECT device_id, system_id, bucket_start, sample_count,
                       temperature_avg, temperature_max
                FROM grid_tie_inverter_summary
                WHERE bucket_type = %s AND bucket_start >= %s AND bucket_start < %s {sys_filter}
                UNION ALL
                SELECT device_id, system_id, bucket_start, sample_count,
                       temperature_avg, temperature_max
                FROM charge_power_summary
                WHERE bucket_type = %s AND bucket_start >= %s AND bucket_start < %s {sys_filter}
            ) t
            JOIN smartsolar_device d ON d.id = t.device_id
            GROUP BY d.id, d.name, d.device_guid, bucket ORDER BY bucket, d.id
        """
        return sql, params_base + params_base

    # ------------------------------------------------------------------
    # Energy distribution
    # ------------------------------------------------------------------
    @api.model
    def get_energy_distribution(self, time_range='24h', system_id=None):
        """Energy supplied by inverter vs grid within the selected time range."""
        cfg, date_from, date_to = self._resolve_time_range(time_range, system_id)
        return self._energy_distribution_for_range(cfg, date_from, date_to, system_id, time_range)

    def _energy_distribution_for_range(self, cfg, date_from, date_to, system_id, time_range):
        self.env.flush_all()
        raw = cfg['delta'] <= TIME_RANGE_CONFIG['1month']['delta']
        combined = (raw and (date_to - date_from).total_seconds() <= 86400
                    and self.env.context.get('smartsolar_combine_counters', True))
        stalled = False
        # Raw is exact and still retained for all standard ranges through 1 month.
        if raw:
            if combined:
                inverter, inverter_count, grid, grid_count, stalled = self._read_raw_counter_pair(
                    date_from, date_to, system_id)
            else:
                inverter, inverter_count = self._raw_counter_delta(
                    'limiter_total', date_from, date_to, system_id)
                grid, grid_count = self._raw_counter_delta(
                    'energy_total', date_from, date_to, system_id)
            source = 'raw'
        else:
            params = [date_from, date_to, 'day']
            sys_filter = ''
            if system_id:
                sys_filter = 'AND system_id = %s'
                params.append(int(system_id))
            execute_telemetry_read(self.env, f"""
                SELECT COALESCE(SUM(limiter_energy_kwh), 0),
                       COALESCE(SUM(energy_kwh), 0), COUNT(*)
                  FROM grid_tie_inverter_summary
                 WHERE bucket_start >= %s AND bucket_start < %s
                   AND bucket_type = %s {sys_filter}
            """, params)
            row = self.env.cr.fetchone() or (0.0, 0.0, 0)
            inverter = float(row[0] or 0.0)
            grid = float(row[1] or 0.0)
            inverter_count = grid_count = int(row[2] or 0)

            # Daily summary contains only completed local days. Add the partial
            # first/current day from raw without overlapping complete buckets.
            edge_cfg = {'source': 'daily', 'bucket': 'day'}
            for _raw_cfg, edge_from, edge_to in self._summary_edge_ranges(
                    edge_cfg, date_from, date_to, system_id):
                value, count = self._raw_counter_delta(
                    'limiter_total', edge_from, edge_to, system_id)
                inverter += value
                inverter_count += count
                value, count = self._raw_counter_delta(
                    'energy_total', edge_from, edge_to, system_id)
                grid += value
                grid_count += count
            source = 'summary+raw'

        estimate = self._distribution_power_estimate(date_from, date_to, system_id)
        trusted = bool(inverter_count and grid_count)
        reason = None
        if raw:
            if not combined:
                filters, params = '', [date_from, date_to]
                if system_id:
                    filters = ' AND system_id = %s'
                    params.append(int(system_id))
                execute_telemetry_read(self.env, """
                    SELECT device_id, MIN(limiter_total),MAX(limiter_total),MIN(energy_total),MAX(energy_total),
                           MAX(ABS(output_power)),MAX(ABS(limiter_power))
                      FROM grid_tie_inverter WHERE record_date >= %s AND record_date < %s
                      {filters} GROUP BY device_id
                """.format(filters=filters), params)
                stalled = any(
                    (row[1] == row[2] and (row[5] or 0) > 1) or
                    (row[3] == row[4] and (row[6] or 0) > 1)
                    for row in self.env.cr.fetchall())
            if stalled:
                trusted = False
                reason = 'Công-tơ thiếu hoặc không thay đổi khi nhánh công suất có điện.'
            # Detect wrong branch mapping/scale when power covers most of the
            # requested window. Do not compare partial-power coverage to a full counter.
            if trusted and estimate['coverage_pct'] >= 80:
                for measured, inferred in zip((inverter,grid),estimate['data']):
                    if inferred is not None and abs(measured-inferred) > max(0.002, abs(inferred)*0.5):
                        trusted = False
                        reason = 'Delta công-tơ không phù hợp với công suất hai nhánh; cần xác minh ánh xạ/đơn vị.'
        else:
            rows = self.env['grid.tie.inverter.summary'].search([
                ('bucket_type','=','day'),('bucket_start','>=',date_from),('bucket_start','<',date_to)]
                + ([('system_id','=',int(system_id))] if system_id else []))
            trusted = trusted and bool(rows) and all(row.quality_version == 4 and all(
                (row.counter_quality or {}).get(field,{}).get('reliable') for field in ('limiter_total','energy_total')) for row in rows)
            if not trusted:
                reason = 'Chất lượng công-tơ summary chưa được xác nhận hoặc công-tơ không cập nhật.'
        if not trusted:
            return dict(estimate, labels=['Điện inverter cấp tải','Điện lấy lưới'], unit='kWh',
                time_range=time_range, estimated=True, reason=reason or 'Thiếu một nhánh công-tơ.',
                note='Ước tính từ công suất inverter và lấy lưới trên cùng phần thời gian có dữ liệu; không ngoại suy.',
                counter_data=[inverter,grid])
        inverter = max(0.0, inverter)
        grid = max(0.0, grid)
        total = inverter + grid
        percentages = [
            round(inverter / total * 100.0, 1) if total else 0.0,
            round(grid / total * 100.0, 1) if total else 0.0,
        ]
        return {
            'labels': ['Điện inverter cấp tải', 'Điện lấy lưới'],
            'data': [round(inverter, 6), round(grid, 6)],
            'estimated': False,
            'note': 'Điện năng theo công-tơ trong khoảng đã chọn.',
            'percentages': percentages,
            'unit': 'kWh',
            'source': source,
            'available': bool(inverter_count or grid_count),
            'time_range': time_range,
        }

    def _read_distribution_power_rows(self, start, end, system_id=None):
        """Return latest power samples per device and timestamp, with edge samples."""
        filters, params = '', [start-timedelta(seconds=300),end+timedelta(seconds=300)]
        if system_id:
            filters = ' AND system_id = %s'
            params.append(int(system_id))
        execute_telemetry_read(self.env, """
            SELECT DISTINCT ON(device_id,record_date) device_id,record_date,output_power,limiter_power,sample_window
              FROM grid_tie_inverter WHERE record_date >= %s AND record_date <= %s
               AND device_id IS NOT NULL {filters} ORDER BY device_id,record_date,id DESC
        """.format(filters=filters),params)
        return self.env.cr.fetchall()

    def _distribution_power_estimate(self, start, end, system_id=None):
        """Integrate both AC branches on the same valid segments; max gap 300 s."""
        from math import isfinite
        from odoo.addons.smartsolar.models.summary_math import window_energy
        raw = defaultdict(list)
        for dev, at, output, grid, window in self._read_distribution_power_rows(start, end, system_id):
            raw[dev].append((at, output, grid, window))
        retained = defaultdict(list)
        if (end-start).total_seconds() > 31*86400:
            domain=[('bucket_type','=','day'),('quality_version','=',4),('bucket_start','>=',start),('bucket_start','<',end)]
            if system_id:domain.append(('system_id','=',int(system_id)))
            for day in self.env['grid.tie.inverter.summary'].search(domain,order='bucket_start'):
                tz=ZoneInfo(day.system_id.timezone or 'Asia/Ho_Chi_Minh')
                local=day.bucket_start.replace(tzinfo=timezone.utc).astimezone(tz)
                right=(local+timedelta(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
                a=(day.power_energy or {}).get('output_power',{})
                b=(day.power_energy or {}).get('grid_import_power',{})
                if right <= end and a.get('value') is not None and b.get('value') is not None and abs(
                        a.get('covered_seconds',0)-b.get('covered_seconds',0)) < 0.001:
                    retained[day.device_id.id].append((day.bucket_start,right,a,b))
        expected=self.env['smartsolar.device'].search([('active','=',True),('device_type','=','grid_tie_inverter')]
            + ([('system_id','=',int(system_id))] if system_id else []))
        devices=set(raw)|set(retained)|set(expected.ids)
        energies=[0.0,0.0];covered=0.0;sources=set()
        def integrate(rows,left,right):
            energy=[0.0,0.0];seconds=0.0
            for _at, _output, _grid, window in rows:
                if not window:
                    continue
                output_energy, coverage = window_energy(window, 'paired_output_power', left, right)
                grid_energy, _coverage = window_energy(window, 'paired_limiter_power', left, right)
                energy[0] += max(0.0, output_energy)
                energy[1] += max(0.0, grid_energy)
                seconds += coverage
            for before,after in zip(rows,rows[1:]):
                if before[3] or after[3]:
                    continue
                dt=(after[0]-before[0]).total_seconds()
                if not 0 < dt <= 300 or not all(value is not None and isfinite(float(value)) for value in before[1:3]+after[1:3]):
                    continue
                lo,hi=max(left,before[0]),min(right,after[0]);span=(hi-lo).total_seconds()
                if span <= 0:continue
                start_offset = (lo-before[0]).total_seconds()
                end_offset = (hi-before[0]).total_seconds()
                for branch in (0,1):
                    old,new=float(before[branch+1]),float(after[branch+1])
                    p0=old+(new-old)*start_offset/dt
                    p1=old+(new-old)*end_offset/dt
                    energy[branch]+=max(0,(p0+p1)/2)*span/3600000
                seconds+=span
            return energy,seconds
        for device in devices:
            cursor=start
            for left,right,a,b in retained[device]:
                values,seconds=integrate(raw[device],cursor,left)
                for branch in (0,1):energies[branch]+=values[branch]
                covered+=seconds
                if seconds:sources.add('raw_power')
                energies[0]+=a['value'];energies[1]+=b['value'];covered+=a['covered_seconds']
                sources.add('summary_power');cursor=right
            values,seconds=integrate(raw[device],cursor,end)
            for branch in (0,1):energies[branch]+=values[branch]
            covered+=seconds
            if seconds:sources.add('raw_power')
        duration=(end-start).total_seconds()*len(devices)
        total=sum(energies)
        return {'data':[round(value,6) for value in energies] if covered else [None,None],
                'percentages':[round(value/total*100,1) if total else 0 for value in energies],
                'available':bool(covered), 'source':'+'.join(sorted(sources)) or None,
                'coverage_pct':round(covered/duration*100,2) if duration else 0,
                'covered_seconds':covered, 'max_gap_seconds':300}

    def _read_raw_counter_pair(self, start, end, system_id=None):
        """Read the window once; seed and order each valid counter independently."""
        scope = ' AND system_id = %s' if system_id else ''
        params = [start, end] + ([int(system_id)] if system_id else [])
        seeds = []
        for branch, field in enumerate(('limiter_total', 'energy_total')):
            seeds.append(f"""
                SELECT p.id, d.device_id, p.record_date, {branch}, p.value
                  FROM active d
                  JOIN LATERAL (
                    SELECT id, record_date, {field} AS value FROM grid_tie_inverter
                     WHERE device_id = d.device_id AND record_date < %s AND {field} >= 0
                       AND (counter_validity->>'{field}') IS DISTINCT FROM 'false'
                       AND ({field} <> 0 OR counter_validity->>'{field}' = 'true')
                     ORDER BY record_date DESC, id DESC LIMIT 1
                  ) p ON TRUE
                 WHERE d.branch = {branch}
            """)
        execute_telemetry_read(self.env, f"""
            WITH samples AS MATERIALIZED (
                SELECT id, device_id, record_date, limiter_total, energy_total,
                       counter_validity->>'limiter_total' AS limiter_valid,
                       counter_validity->>'energy_total' AS energy_valid, output_power, limiter_power
                  FROM grid_tie_inverter
                 WHERE record_date >= %s AND record_date < %s {scope}
            ), valid AS MATERIALIZED (
                SELECT id, device_id, record_date, c.branch, c.value
                  FROM samples
                  CROSS JOIN LATERAL (VALUES (0, limiter_total, limiter_valid),
                                             (1, energy_total, energy_valid)) c(branch, value, validity)
                 WHERE device_id IS NOT NULL AND c.value >= 0
                   AND c.validity IS DISTINCT FROM 'false'
                   AND (c.value <> 0 OR c.validity = 'true')
            ), active AS (
                SELECT DISTINCT device_id, branch FROM valid
            ), ordered AS (
                SELECT record_date, branch, value,
                       LAG(value) OVER (PARTITION BY device_id, branch ORDER BY record_date, id) AS previous
                  FROM (SELECT * FROM valid UNION ALL {' UNION ALL '.join(seeds)}) stream
            ), totals AS (
                SELECT branch, SUM(CASE WHEN previous IS NULL THEN 0
                                        WHEN value >= previous THEN value - previous
                                        ELSE value END) AS energy, COUNT(*) AS samples
                  FROM ordered WHERE record_date >= %s GROUP BY branch
            ), quality AS (
                SELECT COALESCE(BOOL_OR(
                    ((limiter_min = limiter_max OR (limiter_min IS NULL AND limiter_max IS NULL))
                        AND output_max > 1)
                    OR ((energy_min = energy_max OR (energy_min IS NULL AND energy_max IS NULL))
                        AND grid_max > 1)
                ), FALSE) AS stalled
                FROM (
                    SELECT MIN(limiter_total) AS limiter_min, MAX(limiter_total) AS limiter_max,
                           MIN(energy_total) AS energy_min, MAX(energy_total) AS energy_max,
                           MAX(ABS(output_power)) AS output_max, MAX(ABS(limiter_power)) AS grid_max
                      FROM samples GROUP BY device_id
                ) per_device
            )
            SELECT COALESCE(a.energy, 0), COALESCE(a.samples, 0),
                   COALESCE(b.energy, 0), COALESCE(b.samples, 0), quality.stalled
              FROM quality LEFT JOIN totals a ON a.branch = 0 LEFT JOIN totals b ON b.branch = 1
        """, params + [start, start, start])
        inverter, inverter_count, grid, grid_count, stalled = self.env.cr.fetchone()
        return float(inverter), inverter_count, float(grid), grid_count, stalled

    def _raw_counter_delta(self, field, date_from, date_to, system_id=None):
        """Sum ordered counter increments per device and tolerate counter resets."""
        if field not in ('limiter_total', 'energy_total'):
            raise ValueError('Unsupported GTI counter: %s' % field)
        filters = ''
        extra = []
        if system_id:
            filters = ' AND system_id = %s'
            extra.append(int(system_id))
        sql = f"""
            WITH active_devices AS (
                SELECT DISTINCT device_id
                  FROM grid_tie_inverter
                 WHERE record_date >= %s AND record_date < %s
                   AND device_id IS NOT NULL {filters}
                   AND {field} >= 0
                   AND (counter_validity->>'{field}') IS DISTINCT FROM 'false'
                   AND ({field} <> 0 OR counter_validity->>'{field}'='true')
            ), source_rows AS (
                SELECT id, device_id, record_date, {field} AS value,
                       ((counter_validity->>'{field}') IS DISTINCT FROM 'false'
                        AND ({field} <> 0 OR counter_validity->>'{field}'='true')) AS valid_counter
                  FROM grid_tie_inverter
                 WHERE record_date >= %s AND record_date < %s
                   AND device_id IS NOT NULL {filters}
                UNION ALL
                SELECT p.id, p.device_id, p.record_date, p.{field} AS value, TRUE AS valid_counter
                  FROM active_devices d
                  JOIN LATERAL (
                        SELECT id, device_id, record_date, {field}
                          FROM grid_tie_inverter
                         WHERE device_id = d.device_id AND record_date < %s
                           AND {field} >= 0 AND (counter_validity->>'{field}') IS DISTINCT FROM 'false'
                           AND ({field} <> 0 OR counter_validity->>'{field}'='true')
                      ORDER BY record_date DESC, id DESC LIMIT 1
                  ) p ON TRUE
            ), ordered AS (
                SELECT *, LAG(value) OVER (
                    PARTITION BY device_id ORDER BY record_date, id
                ) AS previous_value
                  FROM source_rows
                 WHERE value IS NOT NULL AND value >= 0 AND valid_counter
            )
            SELECT COALESCE(SUM(CASE
                       WHEN value IS NULL OR previous_value IS NULL THEN 0
                       WHEN value >= previous_value THEN value - previous_value
                       ELSE GREATEST(value, 0)
                   END), 0),
                   COUNT(*)
              FROM ordered
             WHERE record_date >= %s AND record_date < %s
        """
        params = (
            [date_from, date_to] + extra
            + [date_from, date_to] + extra
            + [date_from, date_from, date_to]
        )
        execute_telemetry_read(self.env, sql, params)
        row = self.env.cr.fetchone() or (0.0, 0)
        return float(row[0] or 0.0), int(row[1] or 0)

    # ------------------------------------------------------------------
    # Device status
    # ------------------------------------------------------------------
    @api.model
    def get_device_status(self, system_id=None):
        return self._format_device_status(
            self._dashboard_devices(system_id), self._get_settings()['temperature_alert'])

    def _dashboard_devices(self, system_id=None):
        domain = [('active', '=', True)]
        if system_id:
            domain.append(('system_id', '=', int(system_id)))
        return self.env['smartsolar.device'].search(domain)

    def _format_device_status(self, devices, temperature_alert):
        result = []
        now = fields.Datetime.now()

        def local_label(at):
            return _to_utc7(at).strftime('%Y-%m-%d %H:%M:%S') if at else ''

        for dev in devices:
            latest_temp = 0.0
            latest_power = 0.0
            rec = False
            if dev.device_type == 'grid_tie_inverter':
                rec = self.env['grid.tie.inverter'].search_fetch(
                    [('device_id', '=', dev.id)], ['temperature', 'output_power', 'record_date'],
                    limit=1, order='record_date desc')
                if rec:
                    latest_temp = rec.temperature
                    latest_power = rec.output_power
            elif dev.device_type == 'charge_power':
                rec = self.env['charge.power'].search_fetch(
                    [('device_id', '=', dev.id)], ['temperature', 'pv_voltage', 'pv_current', 'record_date'],
                    limit=1, order='record_date desc')
                if rec:
                    latest_temp = rec.temperature
                    latest_power = rec.pv_voltage * rec.pv_current
            status = 'offline'
            last_seen = dev.last_received_at or dev.last_sync_date
            online = dev._telemetry_is_online(now)
            if online:
                status = 'warning' if latest_temp >= temperature_alert else 'online'

            # Tính thời gian offline (phút)
            offline_minutes = None
            if not online and last_seen:
                delta = now - last_seen
                offline_minutes = int(delta.total_seconds() / 60)

            result.append({
                'id': dev.id,
                'name': dev.name or dev.device_guid,
                'guid': dev.device_guid,
                'system_id': dev.system_id.id,
                'type': dev.device_type,
                'is_online': online,
                'status': status,
                'temperature': round(latest_temp, 1),
                'power': round(latest_power, 2),
                'firmware': dev.firmware_version or '',
                'last_sync': local_label(last_seen),
                'last_received': local_label(dev.last_received_at),
                'last_persisted': local_label(rec.record_date if rec else None),
                'last_summarized': local_label(dev.last_summarized_through),
                'system_name': dev.system_id.name if dev.system_id else '',
                'offline_minutes': offline_minutes,
            })
        return result

    # ------------------------------------------------------------------
    # System list
    # ------------------------------------------------------------------
    @api.model
    def get_system_options(self):
        systems = self.env['smartsolar.system'].search([('active', '=', True)])
        return [{'id': s.id, 'name': s.display_name, 'code': s.code} for s in systems]

    # ------------------------------------------------------------------
    # Environment (thời tiết) — chỉ có dữ liệu khi module
    # smartsolar_environment được cài. Truy cập phòng thủ để dashboard
    # không phụ thuộc cứng vào module đó.
    # ------------------------------------------------------------------
    @api.model
    def get_environment(self, system_id=None):
        """Bản ghi môi trường mới nhất (nếu module smartsolar_environment có cài).

        Trả về {available: bool, ...}. available=False khi chưa cài module môi
        trường hoặc chưa có dữ liệu -> frontend ẩn widget, không lỗi.
        """
        if 'smartsolar.environment' not in self.env:
            return {'available': False}

        domain = []
        if system_id:
            domain.append(('system_id', '=', int(system_id)))
        rec = self.env['smartsolar.environment'].search(
            domain, limit=1, order='record_date desc')
        if not rec:
            return {'available': False}

        return {
            'available': True,
            'record_date': _to_utc7(rec.record_date).strftime('%Y-%m-%d %H:%M') if rec.record_date else '',
            'system_name': rec.system_id.name if rec.system_id else '',
            'weather_code': rec.weather_code,
            'weather_description': rec.weather_description or '',
            # current
            'temperature': round(rec.temperature_2m, 1),
            'humidity': round(rec.relative_humidity_2m, 0),
            'wind_speed': round(rec.wind_speed_10m, 1),
            'cloud_cover': round(rec.cloud_cover, 0),
            'pressure': round(rec.surface_pressure, 0),
            'rain': round(rec.rain, 1),
            'precipitation': round(rec.precipitation, 1),
            # daily (hôm nay)
            'sunrise': _to_utc7(rec.sunrise).strftime('%H:%M') if rec.sunrise else '',
            'sunset': _to_utc7(rec.sunset).strftime('%H:%M') if rec.sunset else '',
            'sunshine_hours': round((rec.sunshine_duration or 0) / 3600.0, 1),
            'daylight_hours': round((rec.daylight_duration or 0) / 3600.0, 1),
            'uv_index_max': round(rec.uv_index_max, 1),
            'radiation': round(rec.shortwave_radiation_sum, 2),
            'temp_max': round(rec.temperature_2m_max, 1),
            'wind_max': round(rec.wind_speed_10m_max, 1),
            'rain_probability': round(rec.precipitation_probability_max, 0),
            'rain_sum': round(rec.precipitation_sum, 1),
        }

    # ------------------------------------------------------------------
    # All-in-one fetch
    # ------------------------------------------------------------------
    @api.model
    def get_dashboard_data(self, time_range='24h', system_id=None, end_at=None, include_overview=True,
                           include_energy_comparison=True, include_heatmap=True):
        daily_cache, end_at = {}, fields.Datetime.to_datetime(end_at) if end_at else fields.Datetime.now()
        self = self.with_context(smartsolar_dashboard_end_at=end_at,
            smartsolar_chart_rows={} if self.env.context.get('smartsolar_share_chart_reads', True) else None,
            smartsolar_power_rows={} if time_range == '24h'
            and self.env.context.get('smartsolar_share_power_rows', True) else None)
        reader = self.with_context(smartsolar_dashboard_read_ledger=True)
        balance = reader.get_battery_flow_series(time_range, system_id)
        result = {
            'charge_power': self.get_charge_power_series(time_range=time_range, system_id=system_id),
            'grid_tie': self.get_grid_tie_series(time_range=time_range, system_id=system_id),
            'temperature': self.get_temperature_series(time_range=time_range, system_id=system_id),
            'battery_flow': balance,
            'pv_efficiency': self.get_pv_efficiency_series(time_range=time_range, system_id=system_id, balance=balance),
            'distribution': self.get_energy_distribution(
                time_range=time_range, system_id=system_id),
            'time_range': time_range,
            'system_id': system_id,
        }
        if include_heatmap:
            result['heatmap'] = reader.get_heatmap_data(system_id=system_id)
        if include_energy_comparison:
            result['energy_comparison'] = reader._get_chart_energy_comparison(
                time_range, system_id, daily_cache, end_at)
        if include_overview:
            result.update({
                'kpi': reader._get_dashboard_overview(system_id, daily_cache, end_at),
                'bms': self.env['smartsolar.battery'].get_snapshots(system_id),
                'devices': self.get_device_status(system_id), 'systems': self.get_system_options(),
                'environment': self.get_environment(system_id),
            })
        return result

    @api.model
    def get_bms_history(self, time_range='24h', system_id=None):
        _, start, end = self._resolve_time_range(time_range, system_id)
        batteries = self.env['smartsolar.battery'].search(
            [('active', '=', True)] + ([('system_id', '=', int(system_id))] if system_id else []))
        result = []
        for battery in batteries:
            rows = self.env['smartsolar.battery.telemetry'].search([
                ('battery_id', '=', battery.id), ('record_date', '>=', start),
                ('record_date', '<=', end)], order='record_date desc', limit=10001)
            truncated = len(rows) > 10000
            rows = rows[:10000].sorted('record_date')
            stride = max(1, (len(rows) + 239) // 240)
            sampled = rows[::stride][:239] | rows[-1:]
            result.append({'id': battery.id, 'name': battery.name,
                           'history_enabled': battery.history_enabled,
                           'sample_step_seconds': battery.history_interval * stride,
                           'labels': [r.record_date.replace(tzinfo=timezone.utc).isoformat() for r in sampled],
                           **{k: [r.state.get(k) for r in sampled] for k in
                              ('soc', 'voltage', 'current', 'power', 'cell_delta_voltage', 'battery_temperature_1')},
                           'truncated': truncated})
        return result
