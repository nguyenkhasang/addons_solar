from odoo import models


class IrWebsocket(models.AbstractModel):
    _inherit = 'ir.websocket'

    def _build_bus_channel_list(self, channels):
        def is_solar(channel):
            return isinstance(channel, str) and channel.startswith('smartsolar.realtime.')

        if any(is_solar(channel) for channel in channels):
            allowed = set(self.env['smartsolar.system'].with_context(
                allowed_company_ids=self.env.user.company_ids.ids)._realtime_channels())
            channels = [channel for channel in channels
                        if not is_solar(channel) or channel in allowed]
        return super()._build_bus_channel_list(channels)
