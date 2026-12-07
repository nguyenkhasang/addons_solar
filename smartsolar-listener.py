#!/usr/bin/env python3
"""Run with the same Odoo Python/config as the web service; no HTTP/cron workers."""
import argparse
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import signal
import sys
import threading
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--odoo-dir', required=True)
    parser.add_argument('--config', required=True)
    parser.add_argument('--database')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(args.odoo_dir).resolve()))
    from odoo import api, SUPERUSER_ID
    from odoo.tools import config
    from odoo.modules.module import initialize_sys_path
    from odoo.modules.registry import Registry
    runtime = Path(args.odoo_dir) / '.odoo-runtime'
    runtime.mkdir(exist_ok=True)
    config.parse_config(['-c', args.config, '--no-http', '--logfile', str(runtime / 'listener.log')],
                        setup_logging=True)
    initialize_sys_path()
    dbnames = [args.database] if args.database else config['db_name']
    if isinstance(dbnames, str):
        dbnames = dbnames.split(',')
    if not dbnames or len(dbnames) != 1:
        parser.error('Configure exactly one database or pass --database')
    registry = Registry(dbnames[0])
    from odoo.addons.smartsolar.models.utils import detect_mqsolar_device_type
    from odoo.addons.smartsolar.services.raw_windows import RawWindowSampler
    from odoo.addons.smartsolar.services.websocket_listener import listen, LOCK_NAMESPACE, ListenerLockLost
    logger = logging.getLogger('smartsolar.listener')
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    def worker(system_id):
        try:
            with registry.cursor() as lock_cr:
                lock_cr.execute('SELECT pg_try_advisory_lock(%s, %s)', [LOCK_NAMESPACE, system_id])
                if not lock_cr.fetchone()[0]:
                    return
                lock_cr.commit()  # session lock survives; do not leave an idle transaction
                sampler = RawWindowSampler()
                last_heartbeat = {}
                last_flush = float('-inf')

                def check_lock():
                    try:
                        lock_cr.execute('SELECT 1')
                        lock_cr.commit()
                    except Exception:
                        raise ListenerLockLost() from None

                def load_config():
                    check_lock()
                    with registry.cursor() as cr:
                        env = api.Environment(cr, SUPERUSER_ID, {})
                        system = env['smartsolar.system'].browse(system_id).exists()
                        if not system or not system.active or not system.mqsolar_cloud_token:
                            return None
                        devices = system.device_ids.filtered(lambda d: d.active and d.device_guid)
                        if not devices:
                            return None
                        return {'url': system._build_mqsolar_ws_url(),
                                'devices': sorted(str(d.device_guid) for d in devices)}

                def find_device(env, guid):
                    return env['smartsolar.device'].search([
                        ('system_id', '=', system_id), ('device_guid', '=', guid),
                        ('active', '=', True)], limit=1)

                def save_pending(device, guid):
                    pending = sampler.peek(guid)
                    if not pending:
                        return False, None
                    frame, window = pending
                    try:
                        with device.env.cr.savepoint():
                            saved = device._save_mqsolar_raw_sample(frame, window)
                    except Exception as error:
                        logger.warning('MQSolar history window system=%s write failed: %s',
                                       system_id, type(error).__name__)
                        return False, None
                    label = None
                    if saved:
                        at = datetime.fromtimestamp(frame['_received_at'], timezone(timedelta(hours=7)))
                        label = at.strftime('%Y-%m-%d %H:%M:%S')
                    return True, label

                def flush_due_windows():
                    nonlocal last_flush
                    now = time.monotonic()
                    if now - last_flush < 2:
                        return
                    last_flush = now
                    sampler.close_due(time.time())
                    if not sampler.pending:
                        return
                    check_lock()
                    for guid in list(sampler.pending):
                        with registry.cursor() as cr:
                            env = api.Environment(cr, SUPERUSER_ID, {})
                            device = find_device(env, guid)
                            processed, _label = save_pending(device, guid) if device else (True, None)
                        if processed:
                            sampler.committed(guid)

                def publish(data):
                    check_lock()
                    guid = str(data.get('deviceId') or '')
                    now = time.monotonic()
                    heartbeat_due = now - last_heartbeat.get(guid, float('-inf')) >= 5
                    with registry.cursor() as cr:
                        env = api.Environment(cr, SUPERUSER_ID, {})
                        device = find_device(env, guid)
                        if not device:
                            return False
                        if sampler.config_due(now):
                            sampler.configure(device._get_raw_sample_interval_seconds(), now)
                        payload = data.get('payload')
                        if isinstance(payload, dict):
                            sampler.add(guid, data, detect_mqsolar_device_type(data) or device.device_type)
                        processed, label = save_pending(device, guid)
                        published = device._send_mqsolar_realtime(dict(data, _persisted_label=label))
                        if published and heartbeat_due:
                            device._update_receive_heartbeat(data['_received_at'])
                    # Cursor commits before advancing the sample schedule.
                    if processed:
                        sampler.committed(guid)
                    if published and heartbeat_due:
                        last_heartbeat[guid] = now
                    return published

                try:
                    listen(system_id, stop, load_config, publish, tick=flush_due_windows)
                finally:
                    lock_cr.execute('SELECT pg_advisory_unlock(%s, %s)', [LOCK_NAMESPACE, system_id])
        except Exception as error:
            logger.warning('MQSolar worker system=%s stopped reason=%s', system_id, type(error).__name__)

    workers = {}
    while not stop.is_set():
        with registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            ids = env['smartsolar.system'].search([
                ('active', '=', True), ('device_ids', '!=', False)]).ids
        for system_id in ids:
            if system_id not in workers or not workers[system_id].is_alive():
                thread = threading.Thread(target=worker, args=(system_id,), name=f'mqsolar-{system_id}', daemon=True)
                thread.start()
                workers[system_id] = thread
        stop.wait(15)
    for thread in workers.values():
        thread.join(timeout=15)


if __name__ == '__main__':
    main()
