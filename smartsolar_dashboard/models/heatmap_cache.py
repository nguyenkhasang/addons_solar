"""An hourly projection of raw samples used to validate durable heatmap summaries."""

from datetime import timedelta

from odoo import api, fields, models
from odoo.addons.smartsolar.models.telemetry_access import execute_telemetry_read
from .smartsolar_dashboard import RAW_PV_POWER


HOUR = timedelta(hours=1)
CACHE_WINDOW = timedelta(days=31)
SOURCES = {
    'grid_tie_inverter': ('output_power', 'COALESCE(output_power,0)+COALESCE(limiter_power,0)'),
    'charge_power': (RAW_PV_POWER, 'NULL::double precision'),
}


def uninstall_heatmap_cache(env):
    cr = env.cr
    for table in SOURCES:
        for operation in ('insert', 'update', 'delete'):
            cr.execute(f'DROP TRIGGER IF EXISTS smartsolar_heatmap_{operation} ON {table}')
    cr.execute('DROP FUNCTION IF EXISTS smartsolar_heatmap_invalidate()')
    cr.execute("""
        DROP TABLE IF EXISTS smartsolar_heatmap_hour, smartsolar_heatmap_dirty,
                             smartsolar_heatmap_window, smartsolar_heatmap_removed
    """)


class DashboardHeatmapCache(models.AbstractModel):
    _inherit = 'smartsolar.dashboard'

    def init(self):
        super().init()
        cr = self.env.cr
        cr.execute("""
            CREATE TABLE IF NOT EXISTS smartsolar_heatmap_hour (
                source varchar NOT NULL, bucket_start timestamp NOT NULL,
                company_id integer, system_id integer, device_id integer,
                sum_first double precision, count_first bigint NOT NULL,
                sum_second double precision, count_second bigint NOT NULL
            );
            CREATE INDEX IF NOT EXISTS smartsolar_heatmap_hour_source_bucket_idx
                ON smartsolar_heatmap_hour (source, bucket_start);
            CREATE TABLE IF NOT EXISTS smartsolar_heatmap_dirty (
                bucket_start timestamp PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS smartsolar_heatmap_window (
                singleton boolean PRIMARY KEY CHECK (singleton),
                start_at timestamp NOT NULL, end_at timestamp NOT NULL
            );
            CREATE TABLE IF NOT EXISTS smartsolar_heatmap_removed (
                source varchar NOT NULL, device_id integer NOT NULL, bucket_start timestamp NOT NULL,
                PRIMARY KEY (source, device_id, bucket_start)
            );
        """)
        cr.execute("""
            CREATE OR REPLACE FUNCTION smartsolar_heatmap_invalidate() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP <> 'DELETE' THEN
                    DELETE FROM smartsolar_heatmap_removed removed USING new_rows restored
                     WHERE removed.source=TG_TABLE_NAME AND removed.device_id=restored.device_id
                       AND removed.bucket_start=date_trunc('hour', restored.record_date);
                END IF;
                IF TG_OP = 'DELETE' AND current_setting('smartsolar.raw_retention_purge', true) IS DISTINCT FROM 'on' THEN
                    INSERT INTO smartsolar_heatmap_removed
                    SELECT DISTINCT TG_TABLE_NAME, device_id, date_trunc('hour', record_date) FROM old_rows
                     WHERE device_id IS NOT NULL
                       AND record_date >= (statement_timestamp() AT TIME ZONE 'UTC') - interval '32 days'
                    ON CONFLICT DO NOTHING;
                ELSIF TG_OP = 'UPDATE' THEN
                    INSERT INTO smartsolar_heatmap_removed
                    SELECT DISTINCT TG_TABLE_NAME, prev.device_id, date_trunc('hour', prev.record_date)
                      FROM old_rows prev JOIN new_rows changed USING (id)
                     WHERE prev.device_id IS NOT NULL
                       AND prev.record_date >= (statement_timestamp() AT TIME ZONE 'UTC') - interval '32 days'
                       AND (prev.device_id, date_trunc('hour', prev.record_date))
                           IS DISTINCT FROM (changed.device_id, date_trunc('hour', changed.record_date))
                    ON CONFLICT DO NOTHING;
                END IF;
                EXECUTE 'INSERT INTO smartsolar_heatmap_dirty(bucket_start)
                    SELECT DISTINCT date_trunc(''hour'', record_date)
                    FROM (' || TG_ARGV[0] || ') affected
                    WHERE record_date >= (statement_timestamp() AT TIME ZONE ''UTC'') - interval ''32 days''
                      AND record_date < date_trunc(''hour'', statement_timestamp() AT TIME ZONE ''UTC'')
                    ORDER BY 1
                    ON CONFLICT (bucket_start) DO UPDATE SET bucket_start = EXCLUDED.bucket_start';
                RETURN NULL;
            END;
            $$;
        """)
        # Transition tables deduplicate bulk retention deletes and backfills by hour.
        for table in SOURCES:
            for operation, references, rows in (
                ('INSERT', 'NEW TABLE AS new_rows', 'SELECT record_date FROM new_rows'),
                ('UPDATE', 'OLD TABLE AS old_rows NEW TABLE AS new_rows',
                 'SELECT record_date FROM old_rows UNION ALL SELECT record_date FROM new_rows'),
                ('DELETE', 'OLD TABLE AS old_rows', 'SELECT record_date FROM old_rows'),
            ):
                trigger = f'smartsolar_heatmap_{operation.lower()}'
                cr.execute(f'DROP TRIGGER IF EXISTS {trigger} ON {table}')
                cr.execute(f"""CREATE TRIGGER {trigger}
                    AFTER {operation} ON {table} REFERENCING {references}
                    FOR EACH STATEMENT EXECUTE FUNCTION smartsolar_heatmap_invalidate('{rows}')""")

    @api.model
    def _cron_refresh_heatmap_cache(self):
        cr = self.env.cr
        cr.execute('SELECT pg_try_advisory_xact_lock(194151015)')
        if not cr.fetchone()[0]:
            return
        end = fields.Datetime.now().replace(minute=0, second=0, microsecond=0)
        start = end - CACHE_WINDOW
        cr.execute('SELECT start_at, end_at FROM smartsolar_heatmap_window')
        window = cr.fetchone()
        refresh_from = window[1] if window and window[0] <= start <= window[1] <= end else start

        # Consume markers before rebuilding. Concurrent late writes either leave
        # a marker after commit or serialize with this refresh and retry.
        cr.execute('DELETE FROM smartsolar_heatmap_dirty WHERE bucket_start < %s RETURNING bucket_start', [end])
        dirty = sorted(at for (at,) in cr.fetchall() if start <= at < refresh_from)
        ranges = [(at, at + HOUR) for at in dirty]
        if refresh_from < end:
            ranges.append((refresh_from, end))
        cr.execute('DELETE FROM smartsolar_heatmap_hour WHERE bucket_start < %s OR bucket_start >= %s', [start, end])
        cr.execute('DELETE FROM smartsolar_heatmap_removed WHERE bucket_start < %s', [start])
        if ranges:
            starts, ends = map(list, zip(*ranges))
            cr.execute("""
                DELETE FROM smartsolar_heatmap_hour h
                 USING unnest(%s::timestamp[], %s::timestamp[]) AS span(lo, hi)
                 WHERE h.bucket_start >= span.lo AND h.bucket_start < span.hi
            """, [starts, ends])
            for table, (first, second) in SOURCES.items():
                cr.execute(f"""
                    INSERT INTO smartsolar_heatmap_hour
                    SELECT %s, date_trunc('hour', record_date), company_id, system_id, device_id,
                           SUM({first}), COUNT({first}), SUM({second}), COUNT({second})
                      FROM {table}
                      JOIN unnest(%s::timestamp[], %s::timestamp[]) AS span(lo, hi)
                        ON record_date >= span.lo AND record_date < span.hi
                  GROUP BY 2, 3, 4, 5
                """, [table, starts, ends])
        cr.execute("""
            INSERT INTO smartsolar_heatmap_window VALUES (TRUE, %s, %s)
            ON CONFLICT (singleton) DO UPDATE SET start_at=EXCLUDED.start_at, end_at=EXCLUDED.end_at
        """, [start, end])

    @api.model
    def _heatmap_window(self, start, end):
        cr = self.env.cr
        cr.execute('SELECT start_at, end_at FROM smartsolar_heatmap_window')
        window = cr.fetchone()
        if not window:
            return None, [], [(start, end)]
        first_hour = start.replace(minute=0, second=0, microsecond=0)
        lower = max(window[0], first_hour + (HOUR if first_hour < start else timedelta(0)))
        upper = min(window[1], end.replace(minute=0, second=0, microsecond=0))
        if lower >= upper:
            return None, [], [(start, end)]
        cr.execute('SELECT bucket_start FROM smartsolar_heatmap_dirty WHERE bucket_start >= %s AND bucket_start < %s',
                   [lower, upper])
        dirty = [row[0] for row in cr.fetchall()]
        ranges = [(at, at + HOUR) for at in dirty]
        if start < lower:
            ranges.append((start, lower))
        if upper < end:
            ranges.append((upper, end))
        return (lower, upper), dirty, ranges

    @api.model
    def _heatmap_raw_rows(self, table, window, dirty, ranges, system_id):
        first, second = SOURCES[table]
        scope = ' AND system_id=%s' if system_id else ''
        system_params = [int(system_id)] if system_id else []
        rows = []
        if window:
            company_scope = '' if self.env.su else ' AND company_id=ANY(%s)'
            companies = [] if self.env.su else [self.env.companies.ids]
            self.env.cr.execute(f"""
                SELECT device_id, bucket_start,
                       SUM(sum_first), SUM(count_first), SUM(sum_second), SUM(count_second)
                  FROM smartsolar_heatmap_hour
                 WHERE source=%s AND bucket_start >= %s AND bucket_start < %s
                   AND NOT bucket_start=ANY(%s) {scope} {company_scope}
              GROUP BY device_id, bucket_start
            """, [table, *window, dirty, *system_params, *companies])
            rows.extend(self.env.cr.fetchall())
        if ranges:
            starts, ends = map(list, zip(*ranges))
            execute_telemetry_read(self.env, f"""
                SELECT device_id, date_trunc('hour', record_date),
                       SUM({first}), COUNT({first}), SUM({second}), COUNT({second})
                  FROM {table}
                  JOIN unnest(%s::timestamp[], %s::timestamp[]) AS span(lo, hi)
                    ON record_date >= span.lo AND record_date < span.hi
                 WHERE TRUE {scope}
              GROUP BY 1, 2
            """, [starts, ends, *system_params])
            rows.extend(self.env.cr.fetchall())
        return {(row[0], row[1]): row for row in rows}
