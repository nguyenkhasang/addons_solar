"""Shared, explicit summary semantics; no Odoo dependency."""
from datetime import datetime, timezone
import math

VERSION = 4
MAX_GAP_SECONDS = 300
COUNTER_STALL_TOLERANCE_KWH = 0.002
METRICS = {
    'grid_tie_inverter': {
        'output_power': 'output_power', 'grid_import_power': 'limiter_power',
        'total_load_power': None, 'dc_voltage': 'dc_voltage',
        'ac_voltage': 'ac_voltage', 'inverter_temp': 'temperature'},
    'charge_power': {
        'pv_input': 'charge_power', 'pv_voltage': 'pv_voltage',
        'pv_current': 'pv_current', 'bat_voltage': 'bat_voltage',
        'bat_current': 'bat_current', 'charger_temp': 'temperature'},
}
POWER_KEYS = {'output_power', 'grid_import_power', 'total_load_power', 'pv_input'}
COUNTERS = {
    'grid_tie_inverter': {'energy_total': 'grid_import_power', 'limiter_total': 'output_power'},
    'charge_power': {'total_kwh': 'pv_input'},
}

def finite(value):
    try:
        return value is not None and not isinstance(value, bool) and math.isfinite(float(value))
    except (ValueError, TypeError):
        return False

def counter_is_valid(row, field):
    value = row.get(field)
    declared = (row.get('counter_validity') or {}).get(field)
    return finite(value) and value >= 0 and declared is not False and (value != 0 or declared is True)

def metric_value(row, field):
    if field is None:
        parts = [row.get('output_power'), row.get('limiter_power')]
        return sum(parts) if all(finite(value) for value in parts) else None
    value = row.get(field)
    return float(value) if finite(value) else None


def window_energy(window, metric, start, end):
    """Clip stored coverage. A clipped segment uses its recorded mean power."""
    left = start.replace(tzinfo=timezone.utc).timestamp()
    right = end.replace(tzinfo=timezone.utc).timestamp()
    energy, seconds = 0.0, 0.0
    for a, b, watt_seconds in window['metrics'].get(metric, {}).get('segments', ()):
        overlap = min(b, right) - max(a, left)
        if overlap > 0:
            energy += watt_seconds * overlap / (b - a) / 3600000
            seconds += overlap
    return energy, seconds


def _metric_stats(rows, field, start, end):
    lower, upper = start.isoformat(), end.isoformat()
    sources, lows, highs = [], [], []
    for row in rows:
        window = row.get('sample_window')
        if window:
            stat = window['metrics'].get(field or 'load_power', {}).get('statistics')
            if not stat:
                continue
            if lower <= stat['first_at'] and stat['last_at'] < upper:
                sources.append(stat)
            if lower <= stat['min_at'] < upper:
                lows.append((stat['min'], stat['min_at']))
            if lower <= stat['max_at'] < upper:
                highs.append((stat['max'], stat['max_at']))
            continue
        at = row['record_date']
        value = metric_value(row, field)
        if start <= at < end and value is not None:
            timestamp = at.isoformat()
            sources.append({'count': 1, 'sum': value, 'min': value, 'max': value,
                            'first': value, 'last': value, 'first_at': timestamp, 'last_at': timestamp})
            lows.append((value, timestamp))
            highs.append((value, timestamp))
    statistics, extrema = None, None
    if sources:
        first = min(sources, key=lambda item: item['first_at'])
        last = max(sources, key=lambda item: item['last_at'])
        statistics = {
            'count': sum(item['count'] for item in sources), 'sum': sum(item['sum'] for item in sources),
            'min': min(item['min'] for item in sources), 'max': max(item['max'] for item in sources),
            'first': first['first'], 'first_at': first['first_at'],
            'last': last['last'], 'last_at': last['last_at'],
        }
    if lows and highs:
        low, peak = min(lows), min(highs, key=lambda item: (-item[0], item[1]))
        extrema = {'max': {'value': peak[0], 'observed_at': peak[1]},
                   'min': {'value': low[0], 'observed_at': low[1]}}
    return statistics, extrema


def calculate(rows, table, start, end):
    """Single-device bucket, including adjacent rows/seeds outside the bucket."""
    # A repeated timestamp is one observation; choose the latest received row.
    unique = {row['record_date']: row for row in sorted(rows, key=lambda r: r['id'])}
    rows = [unique[at] for at in sorted(unique)]
    inside = [row for row in rows if start <= row['record_date'] < end]
    duration = (end - start).total_seconds()
    extrema, power, quality, counters, statistics = {}, {}, {}, {}, {}
    for key, field in METRICS[table].items():
        metric_stats, metric_extrema = _metric_stats(rows, field, start, end)
        if metric_stats:
            statistics[key] = metric_stats
        if metric_extrema:
            extrema[key] = metric_extrema
        if key not in POWER_KEYS:
            continue
        energy, seconds, window_seconds = 0.0, 0.0, 0.0
        for row in rows:
            if row.get('sample_window'):
                value, coverage = window_energy(row['sample_window'], field or 'load_power', start, end)
                energy += value
                seconds += coverage
                window_seconds += coverage
        # Preserve interpolation for older instantaneous history and never
        # interpolate through a window, which already supplies integrated energy.
        points = [(row['record_date'], None if row.get('sample_window') else metric_value(row, field))
                  for row in rows]
        for (at0, value0), (at1, value1) in zip(points, points[1:]):
            span = (at1 - at0).total_seconds()
            if value0 is None or value1 is None or not 0 < span <= MAX_GAP_SECONDS:
                continue
            left, right = max(at0, start), min(at1, end)
            covered = (right - left).total_seconds()
            if covered <= 0:
                continue
            p0 = value0 + (value1 - value0) * (left - at0).total_seconds() / span
            p1 = value0 + (value1 - value0) * (right - at0).total_seconds() / span
            energy += (p0 + p1) / 2 * covered / 3600000
            seconds += covered
        power[key] = {'value': energy if seconds else None, 'covered_seconds': seconds,
                      'duration_seconds': duration, 'coverage_pct': seconds / duration * 100,
                      'estimated': True, 'method': (
                          'mixed_samples_and_windows' if 0 < window_seconds < seconds
                          else 'window_integral' if window_seconds else 'trapezoidal_power'),
                      'max_gap_seconds': MAX_GAP_SECONDS}
    for field, power_key in COUNTERS[table].items():
        valid = [row for row in rows if counter_is_valid(row, field)]
        readings = [row[field] for row in inside if counter_is_valid(row, field)]
        delta, resets = 0.0, 0
        for before, after in zip(valid, valid[1:]):
            if not start <= after['record_date'] < end:
                continue
            step = after[field] - before[field]
            if step < 0:
                resets += 1
                step = after[field]
            delta += step
        invalid = len(inside) - len(readings)
        constant = bool(readings) and min(readings) == max(readings)
        estimated_energy = power[power_key]['value']
        stalled = (constant and not delta and estimated_energy is not None
                   and estimated_energy > COUNTER_STALL_TOLERANCE_KWH)
        quality[field] = {'valid_samples': len(readings), 'invalid_samples': invalid,
                          'ambiguous_zero_samples': sum(row.get(field) == 0 and
                              (row.get('counter_validity') or {}).get(field) is not True for row in inside),
                          'min': min(readings) if readings else None,
                          'max': max(readings) if readings else None,
                          'constant': constant, 'reset_count': resets,
                          'reset_interpretation': 'assumed_on_decrease' if resets else None,
                          'stalled_with_power': stalled,
                          'reliable': bool(readings) and not invalid and not stalled}
        counters[field] = {'energy': delta, 'first': readings[0] if readings else None,
                           'last': readings[-1] if readings else None, 'resets': resets}
    return {'power_energy': power, 'metric_extrema': extrema, 'metric_statistics': statistics,
            'counter_quality': quality, 'counters': counters}
