"""Accumulate history from incoming frames without reading the notification bus."""

from collections import defaultdict, deque
from datetime import datetime, timezone
from math import floor, isfinite

from .websocket_listener import RAW_CONFIG_REFRESH_SECONDS, RAW_SAMPLE_SECONDS, raw_sample_seconds

MAX_SAMPLE_GAP = 10
_FIELDS = {
    'charge_power': ('pv_voltage', 'pv_current', 'bat_voltage', 'bat_current',
                     'charge_power', 'temperature'),
    'grid_tie_inverter': ('dc_voltage', 'ac_voltage', 'output_power', 'limiter_power',
                         'total_power', 'temperature'),
}
_POWER_METRICS = {'charge_power', 'pv_input_w', 'battery_output_w', 'output_power',
                  'limiter_power', 'load_power', 'total_power'}


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if not isinstance(value, bool) and isfinite(number) else None


def _product(a, b):
    return a * b if a is not None and b is not None else None


def _metrics(payload, kind):
    values = {key: _number(payload.get(key)) for key in _FIELDS[kind]}
    if kind == 'grid_tie_inverter':
        if values['limiter_power'] is None:
            values['limiter_power'] = _number(payload.get('limmiter_power'))
        output, grid = values['output_power'], values['limiter_power']
        values['load_power'] = output + grid if output is not None and grid is not None else None
        if values['total_power'] is None:
            values['total_power'] = values['load_power']
        values['paired_output_power'] = output if grid is not None else None
        values['paired_limiter_power'] = grid if output is not None else None
    else:
        values['pv_input_w'] = _product(values['pv_voltage'], values['pv_current'])
        values['battery_output_w'] = _product(values['bat_voltage'], values['bat_current'])
    return values


class RawWindow:
    def __init__(self, start, end, interval, kind):
        self.start = start
        self.end = end
        self.interval = interval
        self.kind = kind
        self.frame_count = 0
        self.covered_seconds = 0.0
        self.last_frame = None
        self.statistics = {}
        self.segments = defaultdict(list)

    def observe(self, frame, values, at):
        self.frame_count += 1
        self.last_frame = frame
        observed_at = datetime.fromtimestamp(at, timezone.utc).replace(tzinfo=None).isoformat()
        for key, value in values.items():
            if value is None:
                continue
            stat = self.statistics.setdefault(key, {
                'count': 0, 'sum': 0.0, 'min': value, 'max': value,
                'first': value, 'first_at': observed_at,
                'min_at': observed_at, 'max_at': observed_at,
            })
            stat['count'] += 1
            stat['sum'] += value
            stat['last'], stat['last_at'] = value, observed_at
            if value < stat['min']:
                stat['min'], stat['min_at'] = value, observed_at
            if value > stat['max']:
                stat['max'], stat['max_at'] = value, observed_at

    def accumulate(self, left, right, before, after):
        left, right = max(self.start, left), min(self.end, right)
        if right <= left:
            return
        self.covered_seconds += right - left
        for key, value in before.items():
            if value is None or after.get(key) is None:
                continue
            segments = self.segments[key]
            area = value * (right - left)
            if segments and segments[-1][1] == left:
                segments[-1][1] = right
                segments[-1][2] += area
            else:
                segments.append([left, right, area])

    def result(self):
        metrics = {}
        for key in self.statistics.keys() | self.segments.keys():
            stat = self.statistics.get(key)
            parts = self.segments.get(key, [])
            covered = sum(right - left for left, right, _ in parts)
            area = sum(area for _, _, area in parts)
            metrics[key] = {
                'statistics': stat, 'segments': parts, 'covered_seconds': covered,
                'average': area / covered if covered else (stat['sum'] / stat['count'] if stat else None),
            }
            if key in _POWER_METRICS:
                metrics[key]['energy_kwh'] = area / 3600000 if covered else None
        frame = dict(self.last_frame, payload=dict(self.last_frame['payload']))
        for key in _FIELDS[self.kind]:
            if key in metrics:
                frame['payload'][key] = metrics[key]['average']
        return frame, {
            'start': self.start, 'end': self.end, 'interval_seconds': self.interval,
            'sample_count': self.frame_count, 'covered_seconds': self.covered_seconds,
            'coverage_pct': self.covered_seconds / (self.end - self.start) * 100,
            'metrics': metrics,
        }


class RawWindowSampler:
    def __init__(self):
        self.interval_seconds = RAW_SAMPLE_SECONDS
        self.last_config_check = float('-inf')
        self.windows = {}
        self.last_observation = {}
        self.pending = defaultdict(deque)

    def config_due(self, now):
        return now - self.last_config_check >= RAW_CONFIG_REFRESH_SECONDS

    def configure(self, value, now):
        self.interval_seconds = raw_sample_seconds(value)
        self.last_config_check = now

    def add(self, device, frame, kind):
        at = _number(frame.get('_received_at'))
        payload = frame.get('payload')
        if at is None or not isinstance(payload, dict) or not payload or kind not in _FIELDS:
            return
        previous = self.last_observation.get(device)
        if previous and at <= previous[0]:
            return
        values = _metrics(payload, kind)
        window = self.windows.get(device)
        continuous = previous and previous[2] == kind and at - previous[0] <= MAX_SAMPLE_GAP
        if window and continuous:
            window.accumulate(previous[0], at, previous[1], values)
        if not window or at >= window.end or window.kind != kind:
            boundary = window.end if window and window.kind == kind else at if window else None
            if window:
                self._close(device)
            interval = self.interval_seconds
            start = floor(at / interval) * interval
            if boundary is not None:
                start = max(start, boundary)
            window = RawWindow(start, start + interval, interval, kind)
            self.windows[device] = window
            if continuous:
                window.accumulate(previous[0], at, previous[1], values)
        window.observe(frame, values, at)
        self.last_observation[device] = (at, values, kind)

    def close_due(self, now):
        for device, window in list(self.windows.items()):
            if now >= window.end + MAX_SAMPLE_GAP:
                self._close(device)

    def _close(self, device):
        self.pending[device].append(self.windows.pop(device).result())

    def peek(self, device):
        queue = self.pending.get(device)
        return queue[0] if queue else None

    def committed(self, device):
        queue = self.pending[device]
        queue.popleft()
        if not queue:
            del self.pending[device]
