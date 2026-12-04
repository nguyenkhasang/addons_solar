import logging
from datetime import timedelta

from odoo import _, api, fields, models


_logger = logging.getLogger(__name__)


class SmartSolarChatJob(models.Model):
    _name = 'smartsolar.ai.chat.job'
    _description = 'SmartSolar AI chat job'
    _order = 'id'

    request_message_id = fields.Many2one('mail.message', required=True, ondelete='cascade')
    reply_message_id = fields.Many2one('mail.message', required=True, ondelete='cascade')
    requester_id = fields.Many2one('res.users', required=True, ondelete='cascade')
    channel_id = fields.Many2one('discuss.channel', required=True, ondelete='cascade')
    request_context = fields.Json()
    state = fields.Selection(
        [('queued', 'Queued'), ('running', 'Running'), ('done', 'Done'), ('failed', 'Failed')],
        required=True, default='queued', index=True,
    )

    @api.model
    def _cron_process(self):
        # Odoo locks the scheduled action while it runs, including across worker
        # processes. Any job still marked running was interrupted previously.
        cron = self.env['ir.cron']
        for interrupted in self.search([('state', '=', 'running')]):
            interrupted._finish(_('Lần phân tích trước bị gián đoạn. Vui lòng gửi lại câu hỏi.'), 'failed')
        job = self.search([('state', '=', 'queued')], limit=1)
        if not job:
            cron._commit_progress()
            return

        job.state = 'running'
        cron._commit_progress()
        try:
            answer = job._process_as_requester()
            job._finish(answer, 'done')
        except Exception as error:
            self.env.cr.rollback()
            _logger.warning('SmartSolar AI job %s failed: %s', job.id, type(error).__name__)
            job = job.exists()
            if job:
                job._finish(_('Đã có lỗi khi phân tích. Vui lòng thử lại.'), 'failed')
        exists = self.search_count([('state', '=', 'queued')], limit=1)
        cron._commit_progress(1, remaining=exists)

    def _process_as_requester(self):
        self.ensure_one()
        requester = self.requester_id
        channel = self.channel_id.with_user(requester).with_context(self.request_context or {})
        channel.check_access('read')
        reply = self.reply_message_id
        members = requester.partner_id | reply.author_id
        if (not requester.active or channel.channel_type != 'chat'
                or channel.channel_member_ids.partner_id != members):
            raise PermissionError('The requester can no longer use this conversation')
        message = self.request_message_id.with_env(channel.env)
        message.check_access('read')
        agent = channel.env['smartsolar.ai.agent']
        question = channel._smartsolar_html_to_text(message.body or '').strip()
        history = channel._smartsolar_build_history(message, reply.author_id)
        images = channel._smartsolar_extract_images(message)

        def on_progress(text):
            if not reply.exists():
                return
            channel._smartsolar_update_bot_message(reply, text)
            self.env.cr.commit()

        if images:
            return agent.analyze_images(question, images, history=history, on_progress=on_progress)
        if question:
            return agent.chat(question, history=history, on_progress=on_progress)
        return _('Không có nội dung hoặc ảnh hợp lệ để phân tích.')

    def _finish(self, text, state):
        self.channel_id._smartsolar_update_bot_message(self.reply_message_id, text)
        self.write({'state': state, 'request_context': False})

    @api.autovacuum
    def _gc_completed_chat_jobs(self):
        cutoff = fields.Datetime.now() - timedelta(days=7)
        self.search([('state', 'in', ('done', 'failed')), ('write_date', '<', cutoff)]).unlink()
