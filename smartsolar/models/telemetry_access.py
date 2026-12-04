"""Company scope for analytics that read telemetry outside the ORM."""

import re

from odoo import _
from odoo.exceptions import AccessError


# Keep this aligned with the company record rules. These identifiers are static
# addon tables. They are never obtained from a request or model output.
COMPANY_TABLES = (
    'smartsolar_system', 'smartsolar_device', 'charge_power',
    'grid_tie_inverter', 'charge_power_summary', 'grid_tie_inverter_summary',
    'smartsolar_environment', 'smartsolar_environment_summary',
)
TELEMETRY_TABLE = re.compile(r'\b(?:' + '|'.join(COMPANY_TABLES) + r')\b')


def execute_telemetry_read(env, query, params=()):
    """Apply the ORM's company scope to the tables used by a read-only query.

    Use non-materialized CTEs so PostgreSQL can push the caller's device and
    timestamp predicates down to the table indexes.
    """
    if env.su:
        return env.cr.execute(query, params)
    if not env.user.has_group('base.group_user'):
        raise AccessError(_('Only internal users can read SmartSolar telemetry.'))

    company_ids = env.companies.ids
    tables = sorted(set(TELEMETRY_TABLE.findall(query)))
    if not tables:
        return env.cr.execute(query, params)
    scoped = ', '.join(
        f'{table} AS NOT MATERIALIZED (SELECT * FROM {table} WHERE company_id = ANY(%s))'
        for table in tables
    )
    body = query.lstrip()
    if body[:5].upper() == 'WITH ':
        body = ', ' + body[5:]
    else:
        body = ' ' + body
    return env.cr.execute('WITH ' + scoped + body, [company_ids] * len(tables) + list(params))
