"""Access tokens are opaque and only their SHA-256 is stored: there is no signing key."""

import hashlib

from odoo import fields
from odoo.tests import TransactionCase, tagged
from odoo.tools import convert_file


@tagged("post_install", "-at_install", "tuqui")
class TestTuquiAccessToken(TransactionCase):
    def setUp(self):
        super().setUp()
        self.Tokens = self.env["tuqui.oauth.access.token"].sudo()

    def test_the_database_keeps_only_the_hash(self):
        token = self.Tokens._issue()

        stored = self.Tokens.search([("expires_at", ">", fields.Datetime.now())])
        self.assertEqual(stored.mapped("token_hash"), [hashlib.sha256(token.encode()).hexdigest()])
        self.assertTrue(self.Tokens._is_valid(token))

    def test_updating_the_module_deletes_the_old_signing_key(self):
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param("tuqui.oauth.signing_key", "key-from-before")

        convert_file(self.env.cr, "tuqui", "data/ir_config_parameter_cleanup.xml", {}, mode="update")

        self.assertFalse(ICP.get_param("tuqui.oauth.signing_key"))

    def test_a_new_client_secret_revokes_the_tokens_issued_before(self):
        token = self.Tokens._issue()
        client = self.env["tuqui.oauth.client"].sudo()._get_or_create_singleton()[0]

        client._rotate_secret_silent()

        self.assertFalse(self.Tokens._is_valid(token))

    def test_an_unknown_or_altered_token_is_refused(self):
        token = self.Tokens._issue()

        for candidate in (token[:-2] + "xx", "not-a-token", "", None):
            self.assertFalse(self.Tokens._is_valid(candidate), candidate)

    def test_an_expired_token_is_refused_and_vacuumed(self):
        token = self.Tokens._issue()
        stored = self.Tokens.search([("token_hash", "=", self.Tokens._digest(token))])
        stored.write({"expires_at": fields.Datetime.subtract(fields.Datetime.now(), seconds=1)})

        self.assertFalse(self.Tokens._is_valid(token))
        self.Tokens._gc_expired()
        self.assertFalse(stored.exists())

    def test_revoking_drops_every_token(self):
        first, second = self.Tokens._issue(), self.Tokens._issue()

        self.Tokens._revoke_all()

        self.assertFalse(self.Tokens._is_valid(first))
        self.assertFalse(self.Tokens._is_valid(second))
