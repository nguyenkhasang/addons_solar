# -*- coding: utf-8 -*-
"""Hook Discuss: kích hoạt SmartSolar AI khi user nhắn tin cho bot.

Theo đúng cơ chế OdooBot dùng (_message_post_after_hook trên discuss.channel),
nhưng nhắm vào partner bot riêng 'SmartSolar AI' thay vì OdooBot -> không đụng
onboarding logic của Odoo, không vỡ khi nâng cấp.
"""
from __future__ import annotations

import logging

from markupsafe import Markup

from odoo import _, fields, models
from odoo.exceptions import AccessError
from odoo.addons.mail.tools.discuss import Store

_logger = logging.getLogger(__name__)


class DiscussChannel(models.Model):
    _inherit = 'discuss.channel'

    is_smartsolar_ai_chat = fields.Boolean(
        compute='_compute_is_smartsolar_ai_chat',
        string='SmartSolar AI Chat',
    )

    def _compute_is_smartsolar_ai_chat(self):
        """Đánh dấu đúng DM có bot để client chỉ hiện nút xóa tại đó."""
        bot_user = self.env.ref(
            'smartsolar_ai_chat.user_smartsolar_ai', raise_if_not_found=False)
        bot_partner = bot_user.partner_id if bot_user else self.env['res.partner']
        for channel in self:
            channel.is_smartsolar_ai_chat = bool(
                bot_partner
                and channel.channel_type == 'chat'
                and bot_partner in channel.channel_member_ids.partner_id
            )

    def _to_store_defaults(self, target: Store.Target):
        """Gửi cờ nhận diện ra OWL store của Discuss."""
        values = super()._to_store_defaults(target)
        if target.is_current_user(self.env):
            values.append('is_smartsolar_ai_chat')
        return values

    def action_clear_smartsolar_ai_history(self):
        """Xóa lịch sử trong DM với bot nhưng giữ nguyên kênh để chat tiếp."""
        self.ensure_one()
        current_partner = self.env.user.partner_id
        is_member = current_partner in self.channel_member_ids.partner_id
        if not is_member or not self.is_smartsolar_ai_chat:
            raise AccessError(_(
                'Bạn chỉ có thể xóa lịch sử cuộc trò chuyện SmartSolar AI '
                'mà mình là thành viên.'
            ))

        messages = self.env['mail.message'].sudo().search([
            ('model', '=', 'discuss.channel'),
            ('res_id', '=', self.id),
        ])
        deleted_count = len(messages)
        messages.unlink()
        return {'deleted_count': deleted_count}

    def _message_post_after_hook(self, message, msg_vals):
        result = super()._message_post_after_hook(message, msg_vals)
        try:
            with self.env.cr.savepoint():
                self._smartsolar_ai_maybe_reply(message)
        except Exception as e:
            _logger.exception('SmartSolar AI reply failed: %s', e)
        return result

    def _smartsolar_ai_maybe_reply(self, message):
        """Nếu tin nhắn gửi trong channel có bot AI và không phải do bot gửi,
        chạy planner loop và đăng câu trả lời.

        Đọc từ record `message` (đáng tin hơn dict msg_vals). Log mỗi bước để
        chẩn đoán khi bot không phản hồi.
        """
        # Nguồn duy nhất: partner của bot = user.partner_id (tránh lệch partner).
        bot_user = self.env.ref(
            'smartsolar_ai_chat.user_smartsolar_ai', raise_if_not_found=False)
        if not bot_user:
            _logger.info('SmartSolar AI: không tìm thấy user bot (chưa cài data?)')
            return
        bot_partner = bot_user.partner_id

        # Bỏ qua tin do chính bot đăng (tránh vòng lặp vô tận).
        if message.author_id and message.author_id.id == bot_partner.id:
            return
        # Chỉ xử lý tin bình luận thật của người dùng.
        if message.message_type != 'comment':
            _logger.info('SmartSolar AI: bỏ qua message_type=%s', message.message_type)
            return
        # Replies can include data only the requester can view. Keep them in
        # the requester's direct conversation with the bot.
        member_partners = self.channel_member_ids.partner_id
        if self.channel_type != 'chat' or member_partners != (self.env.user.partner_id | bot_partner):
            return

        question = self._smartsolar_html_to_text(message.body or '').strip()
        has_images = any(attachment.mimetype and attachment.mimetype.startswith('image/')
                         for attachment in message.attachment_ids)
        if not question and not has_images:
            return

        # Enqueue with the reply in the same transaction. The cron cannot see
        # either one until the user's message has committed.
        placeholder = self.sudo().message_post(
            author_id=bot_partner.id,
            body=self._smartsolar_text_to_html('🤔 Đang phân tích...'),
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
        )
        self.env['smartsolar.ai.chat.job'].sudo().create({
            'request_message_id': message.id,
            'reply_message_id': placeholder.id,
            'channel_id': self.id,
            'requester_id': self.env.uid,
            'request_context': {key: self.env.context[key] for key in
                                ('allowed_company_ids', 'lang', 'tz') if key in self.env.context},
        })
        self.env.ref('smartsolar_ai_chat.ir_cron_process_chat').sudo()._trigger()

    def _smartsolar_update_bot_message(self, message, text):
        """Ghi đè nội dung bong bóng bot rồi ĐẨY BUS NGAY để client cập nhật realtime.

        KHÔNG dùng _message_update_content của core vì nó luôn chèn span "(edited)".
        Ta write thẳng body rồi tự phát Store('mail.record/insert') — cùng cơ chế mà
        UI Discuss dùng để re-render đúng bong bóng đó (không tạo tin mới).

        Tác vụ nền commit sau mỗi cập nhật tiến độ để Discuss hiện ngay.
        """
        message.sudo().write({'body': self._smartsolar_text_to_html(text)})
        Store(bus_channel=message._bus_channel()).add(
            message, ['body', 'write_date']).bus_send()

    def _smartsolar_build_history(self, current_message, bot_partner):
        """Dựng danh sách ngữ cảnh hội thoại cho LLM từ các tin TRƯỚC trong kênh.

        Trả về list[{'role': 'user'|'assistant', 'content': str}] theo thứ tự thời
        gian tăng dần, KHÔNG gồm tin hiện tại (nó được thêm riêng ở planner).

        Vai trò: tin do bot đăng -> 'assistant'; tin của người dùng -> 'user'.
        Chỉ lấy tin 'comment' có nội dung; giới hạn theo config history_limit (0 = tắt).
        """
        Param = self.env['ir.config_parameter'].sudo()
        limit = int(Param.get_param('smartsolar_ai.history_limit', 6) or 0)
        if limit <= 0:
            return []

        # Lấy các tin bình luận trước tin hiện tại, mới nhất trước, rồi đảo lại.
        domain = [
            ('model', '=', 'discuss.channel'),
            ('res_id', '=', self.id),
            ('message_type', '=', 'comment'),
            ('id', '<', current_message.id),
        ]
        recent = self.env['mail.message'].sudo().search(
            domain, order='id desc', limit=limit)

        Agent = self.env['smartsolar.ai.agent']
        history = []
        for msg in reversed(recent):
            content = self._smartsolar_html_to_text(msg.body or '').strip()
            if not content:
                continue
            is_bot = msg.author_id and msg.author_id.id == bot_partner.id
            if is_bot:
                # Gỡ các khối phụ do hệ thống chèn ở cuối câu trả lời (thống kê hiệu
                # năng + tiến trình gọi tool): chúng KHÔNG phải nội dung model sinh ->
                # không nạp lại cho LLM, tránh model học theo và bịa lại ở lượt sau.
                # Gỡ tiến trình trước (nó đứng trước khối thống kê), rồi gỡ thống kê.
                content = Agent.strip_progress(content)
                content = Agent.strip_stats(content).strip()
                if not content:
                    continue
            history.append({
                'role': 'assistant' if is_bot else 'user',
                'content': content,
            })
        return history

    # Giới hạn để tránh vượt context / timeout của LLM vision.
    _SMARTSOLAR_MAX_IMAGES = 4
    _SMARTSOLAR_MAX_IMAGE_BYTES = 5 * 1024 * 1024   # ~5MB mỗi ảnh (sau giải mã)

    def _smartsolar_extract_images(self, message):
        """Trích ảnh đính kèm trong tin nhắn -> list dict {'mime', 'b64'}.

        b64 là base64 THUẦN (không tiền tố 'data:'); mime giữ đúng mimetype gốc
        (image/png, image/jpeg...) vì một số API vision (Gemini/OpenAI-compatible)
        đối chiếu mime với dữ liệu và BỎ ảnh nếu nhãn sai -> không được hardcode
        jpeg. provider.build_image_message() dùng cả hai.

        Chỉ lấy attachment 'image/*'. Bỏ qua ảnh quá lớn và giới hạn số lượng để
        không làm vỡ context/timeout của model vision. Log ảnh bị bỏ để chẩn đoán.
        """
        images = []
        for att in message.attachment_ids:
            if len(images) >= self._SMARTSOLAR_MAX_IMAGES:
                _logger.info('SmartSolar AI: bỏ bớt ảnh, chỉ nhận tối đa %d',
                             self._SMARTSOLAR_MAX_IMAGES)
                break
            if not att.mimetype or not att.mimetype.startswith('image/'):
                continue
            # att.datas là base64 (bytes hoặc str tùy phiên bản). Ước lượng kích
            # thước gốc = len(base64) * 3/4 để lọc ảnh quá lớn mà không cần decode.
            data = att.datas
            if not data:
                continue
            b64 = data.decode('ascii') if isinstance(data, bytes) else data
            approx_bytes = len(b64) * 3 // 4
            if approx_bytes > self._SMARTSOLAR_MAX_IMAGE_BYTES:
                _logger.info('SmartSolar AI: bỏ ảnh "%s" vì quá lớn (~%d bytes)',
                             att.name, approx_bytes)
                continue
            images.append({'mime': att.mimetype, 'b64': b64})
        return images

    @staticmethod
    def _smartsolar_html_to_text(html):
        """Bóc thẻ HTML thô từ body tin nhắn thành text để đưa cho LLM."""
        import re
        text = re.sub(r'<br\s*/?>', '\n', html or '')
        text = re.sub(r'<[^>]+>', '', text)
        # Giải mã một số entity phổ biến.
        for a, b in (('&nbsp;', ' '), ('&amp;', '&'), ('&lt;', '<'),
                     ('&gt;', '>'), ('&#39;', "'"), ('&quot;', '"')):
            text = text.replace(a, b)
        return text

    @staticmethod
    def _smartsolar_text_to_html(text):
        """Chuyển câu trả lời text sang HTML an toàn (giữ xuống dòng)."""
        escaped = (text or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        return Markup(escaped.replace('\n', '<br/>'))
