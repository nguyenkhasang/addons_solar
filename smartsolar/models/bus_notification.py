from odoo import fields, models


class SmartSolarBusNotification(models.Model):
    _name = 'smartsolar.bus.notification'
    _description = 'Thông báo thời gian thực'
    _auto = False
    _order = 'id desc'
    _rec_name = 'notification_type'

    sent_at = fields.Datetime(string='Thời điểm tạo', readonly=True)
    notification_type = fields.Char(string='Loại thông báo', readonly=True)
    channel_label = fields.Char(string='Kênh', readonly=True)
    message_bytes = fields.Integer(string='Dung lượng (byte)', readonly=True)
    payload_json = fields.Text(string='Nội dung (JSON)', readonly=True)

    def init(self):
        # Project only known SmartSolar payloads and keep private channels masked.
        self.env.cr.execute("""
            CREATE OR REPLACE VIEW smartsolar_bus_notification AS
            SELECT id,
                   create_date AS sent_at,
                   message::json ->> 'type' AS notification_type,
                   CASE
                       WHEN channel::json ->> 1 ~ '^smartsolar[.]realtime[.][0-9]+$'
                           THEN channel::json ->> 1
                       WHEN json_typeof(channel::json -> 2) = 'number'
                           THEN 'Kênh bản ghi'
                       ELSE 'Kênh nội bộ'
                   END AS channel_label,
                   octet_length(message) AS message_bytes,
                   CASE
                       WHEN channel::json ->> 1 ~ '^smartsolar[.]realtime[.][0-9]+$'
                        AND message::json ->> 'type' IN ('smartsolar_data', 'smartsolar_bms')
                           THEN jsonb_pretty((message::json -> 'payload')::jsonb)
                   END AS payload_json
              FROM bus_bus
        """)
