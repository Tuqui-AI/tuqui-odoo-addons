import logging

from odoo import models
from odoo.tools import html2plaintext

_logger = logging.getLogger(__name__)

# WhatsApp's own ceiling for a text message; also bounds what one event carries.
MAX_TEXT = 4096
# Odoo deletes WhatsApp messages after 15 days; this bounds a chat with a busy past.
SENT_BEFORE_MAX = 20
# Outbound states of a message that actually reached WhatsApp.
LEFT_STATES = ("sent", "delivered", "read", "replied")


class DiscussChannel(models.Model):
    _inherit = "discuss.channel"

    def message_post(self, *args, **kwargs):
        message = super().message_post(*args, **kwargs)
        if len(self) != 1 or self.channel_type != "whatsapp" or not message:
            return message
        if kwargs.get("whatsapp_inbound_msg_uid"):
            self._tuqui_notify(message, "whatsapp_inbound", sent_before=True)
        elif (
            kwargs.get("message_type") == "whatsapp_message"
            and not self.env.context.get("tuqui_whatsapp_reply")
            and message[:1].author_id != self.whatsapp_partner_id
        ):
            # A person of the business answered: Tuqui holds the chat for them.
            self._tuqui_notify(message, "whatsapp_human_reply")
        return message

    def _tuqui_notify(self, message, kind, sent_before=False):
        """Queue the event for the agent bound to this chat's number. Never raises.

        Inbound messages land here from Meta's webhook request: an exception
        would roll back the customer's message, and Meta does not retry.
        """
        agent = self.wa_account_id.sudo().tuqui_agent_external_id
        if not agent:
            return
        try:
            with self.env.cr.savepoint():
                values = self._tuqui_message_values(message)
                if sent_before:
                    values["sent_before"] = self._tuqui_sent_before_or_nothing(message)
                self.env["tuqui.event"]._enqueue(
                    agent,
                    "discuss.channel",
                    self.id,
                    trigger_ref={"kind": kind, "whatsapp": values},
                )
        except Exception:
            _logger.exception("tuqui_whatsapp: could not queue %s for channel %s", kind, self.id)

    def _tuqui_message_values(self, message):
        message = message[:1].sudo()
        author = message.author_id
        return {
            "account_id": self.wa_account_id.id,
            "phone_uid": self.wa_account_id.sudo().phone_uid or None,
            "channel_id": self.id,
            "message_id": message.id,
            "parent_message_id": message.parent_id.id or None,
            "date": message.date.isoformat() if message.date else None,
            "text": html2plaintext(message.body or "").strip()[:MAX_TEXT],
            "author": {
                "partner_id": author.id or None,
                "name": author.name or "",
                "is_customer": author == self.whatsapp_partner_id,
            },
            # Whose chat it is, whoever wrote: Tuqui names the thread after them.
            "customer": {
                "partner_id": self.whatsapp_partner_id.id or None,
                "name": self.whatsapp_partner_id.name or "",
                "phone": self.whatsapp_number or None,
            },
            "attachments": [
                {"id": att.id, "name": att.name, "mimetype": att.mimetype, "voice": bool(att.voice_ids)}
                for att in message.attachment_ids
            ],
        }

    def _tuqui_sent_before_or_nothing(self, message):
        """``_tuqui_sent_before``, or nothing when it fails: the customer's message travels regardless."""
        try:
            with self.env.cr.savepoint():
                return self._tuqui_sent_before(message)
        except Exception:
            _logger.exception("tuqui_whatsapp: could not read what was sent before message %s", message.id)
            return []

    def _tuqui_sent_before(self, message):
        """What the business sent this number from outside the chat since the customer last wrote.

        A template or a mass send leaves from a document, so the chat never told
        Tuqui about it. What the chat itself carried (a person's or Tuqui's reply)
        was already reported and stays out.
        """
        message = message[:1].sudo()
        # Odoo opens a new chat for the same number when the last one is not
        # reachable: the customer's last message may be in any of them.
        chats = (
            self.env["discuss.channel"]
            .sudo()
            .search(
                [
                    ("channel_type", "=", "whatsapp"),
                    ("wa_account_id", "=", self.wa_account_id.id),
                    ("whatsapp_number", "=", self.whatsapp_number),
                ]
            )
        )
        previous = (
            self.env["mail.message"]
            .sudo()
            .search(
                [
                    ("model", "=", "discuss.channel"),
                    ("res_id", "in", chats.ids),
                    ("author_id", "in", chats.whatsapp_partner_id.ids),
                    ("id", "<", message.id),
                ],
                order="id desc",
                limit=1,
            )
        )
        domain = [
            ("wa_account_id", "=", self.wa_account_id.id),
            ("mobile_number_formatted", "=", self.whatsapp_number),
            ("message_type", "=", "outbound"),
            ("state", "in", LEFT_STATES),
            ("mail_message_id", "<", message.id),
            "!",
            "&",
            ("mail_message_id.model", "=", "discuss.channel"),
            ("mail_message_id.message_type", "=", "whatsapp_message"),
        ]
        if previous:
            # Posted after the customer last wrote, or posted before and still queued
            # then: a mass send posts at once and leaves with the cron. What was
            # already reported comes again at most; Tuqui keeps each message once.
            domain += ["|", ("mail_message_id", ">", previous.id), ("tuqui_sent_at", ">", previous.date)]
        sent = self.env["whatsapp.message"].sudo().search(domain, order="id desc", limit=SENT_BEFORE_MAX)
        result = []
        for wa in reversed(sent):
            sent_at = wa.tuqui_sent_at or wa.mail_message_id.date
            result.append(
                {
                    "message_id": wa.mail_message_id.id,
                    "date": sent_at.isoformat() if sent_at else None,
                    "text": html2plaintext(wa.mail_message_id.body or "").strip()[:MAX_TEXT],
                }
            )
        return result
