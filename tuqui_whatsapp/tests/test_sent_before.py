"""What the business sent a customer from outside the chat travels with their next message.

A template or a mass send goes out from a document (a partner, a registration),
not from the chat, so the agent never saw it. When the customer answers, the
inbound event carries what was sent to their number since they last wrote:
* sent from a document, in order, oldest first;
* only what actually left (not queued, failed or cancelled);
* nothing the chat itself already reported (a person's or Tuqui's reply);
* only for this number, whichever chat of it the customer last wrote in;
* a template still queued when the customer wrote travels with the next message,
  dated when it left;
* one read or answered after the customer wrote does not travel again.
"""

from datetime import timedelta
from unittest.mock import patch

from markupsafe import Markup
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import TuquiWhatsappCase


@tagged("post_install", "-at_install", "tuqui")
class TestTuquiWhatsappSentBefore(TuquiWhatsappCase):
    def _send_from_document(self, body, state="sent", number="911234567891"):
        """A template sent from the customer's partner form, as the composer leaves it."""
        message = self.whatsapp_customer._message_log(body=Markup(body), message_type="whatsapp_message")
        return self.env["whatsapp.message"].create(
            {
                "mail_message_id": message.id,
                "message_type": "outbound",
                "mobile_number": f"+{number}",
                "mobile_number_formatted": number,
                "state": state,
                "wa_account_id": self.whatsapp_account.id,
            }
        )

    def _sent_before(self):
        return self._events()[-1]._payload()["whatsapp"].get("sent_before")

    def test_a_template_sent_before_the_first_message_travels_with_it(self):
        reminder = self._send_from_document("<p>Te esperamos mañana a las 18</p>")
        self._receive(self.channel, "si, gracias 🎊")

        self.assertEqual(
            self._sent_before(),
            [
                {
                    "message_id": reminder.mail_message_id.id,
                    "date": reminder.tuqui_sent_at.isoformat(),
                    "text": "Te esperamos mañana a las 18",
                }
            ],
        )

    def test_only_what_was_sent_since_the_customer_last_wrote(self):
        self._send_from_document("<p>Primer aviso</p>")
        self._receive(self.channel, "hola")
        self._send_from_document("<p>Segundo aviso</p>")
        self._send_from_document("<p>Tercer aviso</p>")
        self._receive(self.channel, "dale")

        self.assertEqual([m["text"] for m in self._sent_before()], ["Segundo aviso", "Tercer aviso"])

    def test_what_did_not_leave_does_not_travel(self):
        for state in ("outgoing", "error", "bounced", "cancel"):
            self._send_from_document(f"<p>{state}</p>", state=state)
        self._receive(self.channel, "hola")

        self.assertFalse(self._sent_before())

    def test_what_the_chat_already_reported_does_not_travel(self):
        self._receive(self.channel, "hola")
        with self.mockWhatsappGateway():
            self.channel.with_user(self.user_wa_admin).message_post(
                body="Te atiendo yo", message_type="whatsapp_message", subtype_xmlid="mail.mt_comment"
            )
        self._receive(self.channel, "gracias")

        self.assertFalse(self._sent_before())

    def test_another_number_does_not_travel(self):
        self._send_from_document("<p>Para otro</p>", number="911234567899")
        self._receive(self.channel, "hola")

        self.assertFalse(self._sent_before())

    def test_a_human_reply_carries_nothing_sent_before(self):
        self._send_from_document("<p>Aviso</p>")
        with self.mockWhatsappGateway():
            self.channel.with_user(self.user_wa_admin).message_post(
                body="Te atiendo yo", message_type="whatsapp_message", subtype_xmlid="mail.mt_comment"
            )

        self.assertNotIn("sent_before", self._events()[-1]._payload()["whatsapp"])

    def test_a_template_queued_when_the_customer_wrote_travels_with_the_next_message(self):
        """A mass send posts its message at once and leaves with the cron, maybe after the customer wrote."""
        queued = self._send_from_document("<p>Te esperamos el lunes</p>", state="outgoing")
        hola = self._receive(self.channel, "hola")
        self.assertFalse(self._sent_before())
        hola.date -= timedelta(minutes=5)
        queued.state = "sent"
        self._receive(self.channel, "dale")

        (sent,) = self._sent_before()
        self.assertEqual(sent["text"], "Te esperamos el lunes")
        self.assertEqual(sent["date"], queued.tuqui_sent_at.isoformat())

    def test_a_later_sent_status_keeps_when_it_left(self):
        """Odoo writes 'sent' as it sends, and Meta's status webhook writes it again later."""
        reminder = self._send_from_document("<p>Aviso</p>")
        reminder.tuqui_sent_at -= timedelta(minutes=10)
        left = reminder.tuqui_sent_at
        reminder.write({"state": "sent"})

        self.assertEqual(reminder.tuqui_sent_at, left)

    def test_what_the_customer_answered_in_another_chat_of_the_number_does_not_travel_again(self):
        """Odoo opens a new chat for the same number when the one before is not reachable."""
        self._send_from_document("<p>Aviso viejo</p>")
        self._receive(self.channel, "visto")
        new_chat = self.env["discuss.channel"].create(
            {
                "channel_partner_ids": [(4, self.user_wa_admin.partner_id.id)],
                "channel_type": "whatsapp",
                "name": "Customer chat, again",
                "wa_account_id": self.whatsapp_account.id,
                "whatsapp_number": self.channel.whatsapp_number,
                "whatsapp_partner_id": self.whatsapp_customer.id,
            }
        )
        self._receive(new_chat, "hola de nuevo")

        self.assertFalse(self._sent_before())

    def test_a_template_read_after_the_customer_wrote_does_not_travel_again(self):
        """Reading it, or answering it, changes its state after the customer wrote, not when it left."""
        reminder = self._send_from_document("<p>Aviso viejo</p>")
        reminder.tuqui_sent_at -= timedelta(minutes=10)
        visto = self._receive(self.channel, "visto")
        visto.date -= timedelta(minutes=5)
        reminder.state = "read"
        self._receive(self.channel, "otra cosa")

        self.assertFalse(self._sent_before())

    @mute_logger("odoo.addons.tuqui_whatsapp.models.discuss_channel")
    def test_a_failure_reading_what_was_sent_still_delivers_the_message(self):
        self._send_from_document("<p>Aviso</p>")
        with patch.object(type(self.channel), "_tuqui_sent_before", side_effect=ValueError("boom")):
            self._receive(self.channel, "hola")

        whatsapp = self._events()[-1]._payload()["whatsapp"]
        self.assertEqual((whatsapp["text"], whatsapp["sent_before"]), ("hola", []))
