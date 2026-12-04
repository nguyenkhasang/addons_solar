# -*- coding: utf-8 -*-

from unittest.mock import patch

from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase


class TestClearChatHistory(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.bot_user = cls.env.ref('smartsolar_ai_chat.user_smartsolar_ai')
        cls.user = cls.env['res.users'].create({
            'name': 'SmartSolar history test user',
            'login': 'smartsolar_history_test_user',
        })
        cls.channel = cls.env['discuss.channel'].with_user(cls.user).create({
            'name': 'SmartSolar history test',
            'channel_type': 'chat',
            'channel_member_ids': [
                (0, 0, {'partner_id': cls.user.partner_id.id}),
                (0, 0, {'partner_id': cls.bot_user.partner_id.id}),
            ],
        })

    def test_clear_history_keeps_channel(self):
        self.channel.message_post(body='Câu hỏi thử nghiệm', message_type='comment')
        self.channel.message_post(
            author_id=self.bot_user.partner_id.id,
            body='Câu trả lời thử nghiệm',
        )

        result = self.channel.with_user(self.user).action_clear_smartsolar_ai_history()

        self.assertGreaterEqual(result['deleted_count'], 2)
        self.assertTrue(self.channel.exists())
        remaining = self.env['mail.message'].search_count([
            ('model', '=', 'discuss.channel'),
            ('res_id', '=', self.channel.id),
        ])
        self.assertEqual(remaining, 0)
        self.assertFalse(self.env['smartsolar.ai.chat.job'].search([('channel_id', '=', self.channel.id)]))

    def test_non_member_cannot_clear_history(self):
        outsider = self.env['res.users'].create({
            'name': 'SmartSolar history outsider',
            'login': 'smartsolar_history_outsider',
        })
        with self.assertRaises(AccessError):
            self.channel.with_user(outsider).action_clear_smartsolar_ai_history()

    def test_chat_job_runs_under_requester_and_updates_existing_reply(self):
        question = self.channel.message_post(body='Kiểm tra công suất', message_type='comment')
        jobs = self.env['smartsolar.ai.chat.job']
        job = jobs.search([('request_message_id', '=', question.id)])
        self.assertEqual(job.state, 'queued')
        self.assertEqual(job.requester_id, self.user)

        def answer(agent, text, *, history, on_progress):
            self.assertEqual(agent.env.uid, self.user.id)
            self.assertEqual(text, 'Kiểm tra công suất')
            on_progress('Đang đọc dữ liệu')
            return 'Đã đọc dữ liệu'

        with patch.object(type(self.env['smartsolar.ai.agent']), 'chat', autospec=True, side_effect=answer), \
                patch.object(self.env.cr, 'commit'):
            jobs._cron_process()
        self.assertEqual(job.state, 'done')
        self.assertIn('Đã đọc dữ liệu', job.reply_message_id.body)

    def test_interrupted_job_leaves_a_terminal_reply(self):
        question = self.channel.message_post(body='Câu hỏi bị gián đoạn', message_type='comment')
        jobs = self.env['smartsolar.ai.chat.job']
        job = jobs.search([('request_message_id', '=', question.id)])
        job.state = 'running'
        with patch.object(self.env.cr, 'commit'):
            jobs._cron_process()
        self.assertEqual(job.state, 'failed')
        self.assertIn('bị gián đoạn', job.reply_message_id.body)

    def test_group_message_does_not_enqueue_private_analytics(self):
        other = self.env['res.partner'].create({'name': 'SmartSolar group member'})
        group = self.env['discuss.channel'].with_user(self.user).create({
            'name': 'Shared solar conversation',
            'channel_type': 'group',
            'channel_member_ids': [
                (0, 0, {'partner_id': partner.id}) for partner in
                (self.user.partner_id | self.bot_user.partner_id | other)
            ],
        })
        question = group.message_post(body='Kiểm tra công suất', message_type='comment')
        self.assertFalse(self.env['smartsolar.ai.chat.job'].search([('request_message_id', '=', question.id)]))
