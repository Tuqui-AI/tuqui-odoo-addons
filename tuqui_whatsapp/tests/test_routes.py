"""The routes Tuqui calls: list and bind numbers, and write in a chat.

What matters:

* only a caller with a valid access token gets through;
* Tuqui writes only in chats of a number bound to the agent that asks;
* a WhatsApp message goes out only inside the 24-hour window;
* the same reply_key never writes twice;
* a note stays in Odoo and never reaches the customer;
* Tuqui reads only a file the customer sent in that chat, and never past
  its cap or the module's own.
"""

import base64
import json
from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time
from odoo import fields
from odoo.tests import tagged

from .common import AGENT, TuquiWhatsappCase


@tagged("post_install", "-at_install", "tuqui")
class TestTuquiWhatsappRoutes(TuquiWhatsappCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.oauth_client, cls.client_secret = cls._rotate_oauth_secret()

    def setUp(self):
        super().setUp()
        self.oauth_client.write({"state": "active"})

    def _token(self):
        resp = self.url_open(
            "/tuqui/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.oauth_client.client_id,
                "client_secret": self.client_secret,
            },
            headers={"X-Odoo-Database": self.env.cr.dbname},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    def _call(self, path, body=None, token=True, method="POST"):
        headers = {"X-Odoo-Database": self.env.cr.dbname, "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {self._token() if token is True else token}"
        if method == "GET":
            return self.url_open(path, headers=headers)
        return self.url_open(path, data=json.dumps(body or {}), headers=headers)

    def _reply(self, text="Sí, la tenemos en roble.", mode="send", key="run-1:1", channel=None, agent=AGENT):
        return self._call(
            "/tuqui_whatsapp/reply",
            {
                "channel_id": (channel or self.channel).id,
                "agent_id": agent,
                "text": text,
                "mode": mode,
                "reply_key": key,
            },
        )

    # ─── Who may call ────────────────────────────────────────────────────────

    def test_without_a_token_nothing_happens(self):
        self.assertEqual(self._call("/tuqui_whatsapp/reply", {}, token=None).status_code, 401)
        self.assertEqual(self._call("/tuqui_whatsapp/accounts", token="not.a.token", method="GET").status_code, 401)

    def test_a_disconnected_database_writes_nothing(self):
        token = self._token()
        self.oauth_client.write({"state": "disconnected"})
        resp = self._call(
            "/tuqui_whatsapp/bind", {"account_id": self.whatsapp_account.id, "agent_id": "x"}, token=token
        )
        self.assertIn(resp.status_code, (401, 403))

    # ─── Numbers ─────────────────────────────────────────────────────────────

    def test_accounts_lists_numbers_with_their_agent(self):
        resp = self._call("/tuqui_whatsapp/accounts", method="GET")
        self.assertEqual(resp.status_code, 200, resp.text)
        by_id = {a["id"]: a for a in resp.json()["accounts"]}
        self.assertEqual(by_id[self.whatsapp_account.id]["agent_id"], AGENT)
        self.assertIsNone(by_id[self.whatsapp_account_2.id]["agent_id"])

    def test_bind_and_unbind(self):
        resp = self._call("/tuqui_whatsapp/bind", {"account_id": self.whatsapp_account_2.id, "agent_id": "agent-2"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.whatsapp_account_2.sudo().tuqui_agent_external_id, "agent-2")
        self.assertNotIn("mode", resp.json()["account"])
        resp = self._call("/tuqui_whatsapp/bind", {"account_id": self.whatsapp_account_2.id, "agent_id": None})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(self.whatsapp_account_2.sudo().tuqui_agent_external_id)

    def test_unbinding_only_the_agent_it_expects(self):
        self.whatsapp_account.sudo().tuqui_agent_external_id = "agent-y"
        resp = self._call(
            "/tuqui_whatsapp/bind",
            {"account_id": self.whatsapp_account.id, "agent_id": None, "expected_agent_id": AGENT},
        )
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "changed")
        self.assertEqual(self.whatsapp_account.sudo().tuqui_agent_external_id, "agent-y")
        resp = self._call(
            "/tuqui_whatsapp/bind",
            {"account_id": self.whatsapp_account.id, "agent_id": None, "expected_agent_id": "agent-y"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(self.whatsapp_account.sudo().tuqui_agent_external_id)

    def test_a_number_answered_by_another_agent_is_not_taken_silently(self):
        resp = self._call("/tuqui_whatsapp/bind", {"account_id": self.whatsapp_account.id, "agent_id": "agent-2"})
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(self.whatsapp_account.sudo().tuqui_agent_external_id, AGENT)
        resp = self._call(
            "/tuqui_whatsapp/bind", {"account_id": self.whatsapp_account.id, "agent_id": "agent-2", "replace": True}
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    # ─── Writing in a chat ───────────────────────────────────────────────────

    def test_send_inside_the_window_reaches_whatsapp(self):
        self._receive(self.channel, "hola")
        with self.mockWhatsappGateway():
            resp = self._reply()
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["state"], "sent")
        message = self.env["mail.message"].browse(data["message_id"])
        self.assertEqual(message.message_type, "whatsapp_message")
        self.assertEqual(message.author_id, self.env.ref("tuqui_whatsapp.partner_tuqui"))
        self.assertEqual(len(self._wa_msg_sent), 1)
        # Tuqui's own reply never comes back as a person's.
        self.assertEqual(len(self._events()), 1)

    def test_send_outside_the_window_is_refused(self):
        self._receive(self.channel, "hola")
        later = fields.Datetime.now() + timedelta(hours=25)
        with freeze_time(later), self.mockWhatsappGateway():
            resp = self._reply()
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "window_closed")
        self.assertFalse(self._wa_msg_sent)

    def test_note_stays_in_odoo(self):
        with self.mockWhatsappGateway():
            resp = self._reply(text="Derivado por Tuqui", mode="note")
        self.assertEqual(resp.status_code, 200, resp.text)
        message = self.env["mail.message"].browse(resp.json()["message_id"])
        self.assertEqual(message.message_type, "comment")
        self.assertEqual(message.subtype_id, self.env.ref("mail.mt_note"))
        self.assertFalse(message.wa_message_ids)
        self.assertFalse(self._wa_msg_sent)

    def test_same_reply_key_writes_once(self):
        self._receive(self.channel, "hola")
        with self.mockWhatsappGateway():
            first = self._reply(key="run-7:1").json()
            second = self._reply(key="run-7:1").json()
        self.assertEqual(first["message_id"], second["message_id"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(len(self._wa_msg_sent), 1)

    def test_only_chats_of_the_agent_that_asks(self):
        other = self.env["discuss.channel"].create(
            {
                "channel_type": "whatsapp",
                "name": "Chat of another number",
                "wa_account_id": self.whatsapp_account_2.id,
                "whatsapp_number": "911234567891",
                "whatsapp_partner_id": self.whatsapp_customer.id,
            }
        )
        self._receive(other, "hola")
        with self.mockWhatsappGateway():
            foreign_chat = self._reply(channel=other)
            other_agent = self._reply(agent="agent-2", key="run-1:2")
        self.assertEqual(foreign_chat.status_code, 403, foreign_chat.text)
        self.assertEqual(other_agent.status_code, 403, other_agent.text)
        self.assertFalse(self._wa_msg_sent)

    def test_bad_requests(self):
        for body in (
            {"text": "", "mode": "send", "reply_key": "k"},
            {"text": "hola", "mode": "shout", "reply_key": "k"},
            {"text": "hola", "mode": "send"},
            {"text": "x" * 4097, "mode": "send", "reply_key": "k"},
        ):
            with self.subTest(body=body):
                resp = self._call("/tuqui_whatsapp/reply", {"channel_id": self.channel.id, "agent_id": AGENT, **body})
                self.assertEqual(resp.status_code, 400, resp.text)

    # ─── Reading what the customer sent ──────────────────────────────────────

    def _attachment(self, attachment, channel=None, agent=AGENT, max_bytes=1024):
        return self._call(
            "/tuqui_whatsapp/attachment",
            {
                "channel_id": (channel or self.channel).id,
                "agent_id": agent,
                "attachment_id": attachment.id,
                "max_bytes": max_bytes,
            },
        )

    def test_the_file_a_customer_sent_comes_back_whole(self):
        message = self._receive(self.channel, "", attachments=[("factura.pdf", b"%PDF-1.4 factura 0001")])
        attachment = message.attachment_ids
        resp = self._attachment(attachment)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(base64.b64decode(data["data"]), b"%PDF-1.4 factura 0001")
        self.assertEqual(
            (data["id"], data["name"], data["mimetype"]), (attachment.id, "factura.pdf", attachment.mimetype)
        )

    def test_only_files_of_a_chat_of_the_agent_that_asks(self):
        other = self.env["discuss.channel"].create(
            {
                "channel_type": "whatsapp",
                "name": "Another chat of the same number",
                "wa_account_id": self.whatsapp_account.id,
                "whatsapp_number": "911234567892",
                "whatsapp_partner_id": self.whatsapp_customer.id,
            }
        )
        mine = self._receive(self.channel, "", attachments=[("a.pdf", b"%PDF-1.4 a")]).attachment_ids
        theirs = self._receive(other, "", attachments=[("b.pdf", b"%PDF-1.4 b")]).attachment_ids
        loose = self.env["ir.attachment"].create({"name": "secret.txt", "raw": b"not a chat file"})
        team_note = self.channel.message_post(
            body="Internal price list",
            attachments=[("precios.pdf", b"%PDF-1.4 precios")],
            author_id=self.user_wa_admin.partner_id.id,
            message_type="comment",
            subtype_xmlid="mail.mt_note",
        ).attachment_ids

        self.assertEqual(self._attachment(mine, agent="agent-2").status_code, 403)
        for attachment in (theirs, loose, team_note):
            with self.subTest(attachment=attachment.name):
                resp = self._attachment(attachment)
                self.assertEqual(resp.status_code, 404, resp.text)
                self.assertNotIn("data", resp.text)

    def test_a_file_over_the_cap_is_not_sent(self):
        attachment = self._receive(self.channel, "", attachments=[("big.pdf", b"%PDF-1.4 " + b"x" * 64)]).attachment_ids
        resp = self._attachment(attachment, max_bytes=16)
        self.assertEqual(resp.status_code, 413, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "too_large")
        self.assertNotIn("data", resp.json())

    def test_a_big_cap_does_not_lift_the_module_ceiling(self):
        attachment = self._receive(self.channel, "", attachments=[("big.pdf", b"%PDF-1.4 " + b"x" * 64)]).attachment_ids
        with patch("odoo.addons.tuqui_whatsapp.controllers.main.MAX_ATTACHMENT_BYTES", 16):
            resp = self._attachment(attachment, max_bytes=10**12)
        self.assertEqual(resp.status_code, 413, resp.text)
        self.assertNotIn("data", resp.json())

    def test_a_file_without_content_is_an_error_not_an_empty_file(self):
        attachment = self._receive(self.channel, "", attachments=[("lost.pdf", b"%PDF-1.4 lost")]).attachment_ids
        # A row that keeps its size but lost its content. Not a missing file in the filestore:
        # Odoo logs that read with a traceback, and runbot fails the build on it.
        self.env.cr.execute(
            "UPDATE ir_attachment SET store_fname = NULL, db_datas = NULL WHERE id = %s", [attachment.id]
        )
        attachment.invalidate_recordset()
        resp = self._attachment(attachment)
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "empty")

    def test_reading_needs_the_file_and_the_cap(self):
        for body in ({"attachment_id": 1}, {"max_bytes": 1024}, {"attachment_id": "1", "max_bytes": 1024}):
            with self.subTest(body=body):
                resp = self._call(
                    "/tuqui_whatsapp/attachment", {"channel_id": self.channel.id, "agent_id": AGENT, **body}
                )
                self.assertEqual(resp.status_code, 400, resp.text)
