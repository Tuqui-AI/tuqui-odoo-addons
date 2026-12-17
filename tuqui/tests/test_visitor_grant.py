import hashlib
import json
import time
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode

from freezegun import freeze_time
from odoo import api, fields
from odoo.exceptions import UserError
from odoo.http.session import session_store
from odoo.tests import HttpCase, tagged

from ..models.tuqui_visitor_grant import _credential_check
from .test_rpc import _rotate_oauth_secret


@tagged("post_install", "-at_install", "tuqui")
class TestTuquiVisitorGrant(HttpCase):
    """The visitor grant: who a widget visitor is, as this database vouches for it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.client_id, cls.client_secret = _rotate_oauth_secret(cls.env)
        cls.oauth_client = cls.env["tuqui.oauth.client"].sudo()._get_singleton()
        cls.oauth_client.write({"state": "active", "read_only": False})
        cls.Grant = cls.env["tuqui.visitor.grant"].sudo()
        cls.portal_user = cls.env["res.users"].create(
            {
                "name": "Tuqui Visitor Portal",
                "login": "tuqui_visitor_portal",
                "group_ids": [(6, 0, [cls.env.ref("base.group_portal").id])],
            }
        )
        cls.public_user = cls.env.ref("base.public_user")
        cls.embed_id = "11111111-2222-3333-4444-555555555555"
        # A base without the site's apps: the tests open countries to the public.
        cls.env["ir.config_parameter"].sudo().set_str("tuqui.visitor_public_models", "res.country")

    # ─── Helpers ─────────────────────────────────────────────────────

    def _headers(self, token=None, **extra):
        headers = {"X-Odoo-Database": self.env.cr.dbname, "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        headers.update(extra)
        return headers

    def _token(self):
        resp = self.url_open(
            "/tuqui/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            headers={"X-Odoo-Database": self.env.cr.dbname},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["access_token"]

    def _exchange(self, nonce, embed_id=None, token=None):
        return self.url_open(
            "/tuqui/visitor/exchange",
            data=json.dumps({"nonce": nonce, "embed_id": embed_id or self.embed_id}),
            headers=self._headers(token or self._token()),
        )

    def _live_session(self):
        session = session_store().new()
        session_store().save(session)
        return session

    def _portal_nonce(self):
        return self.Grant._issue_nonce(
            self.portal_user, read_only=False, embed_id=self.embed_id, session_identifier=self._live_session().sid[:42]
        )

    def _grant_for(self, user, read_only=False, session=None):
        # An empty session is an empty dict: falsy, but still a session.
        session = self._live_session() if session is None else session
        nonce = self.Grant._issue_nonce(
            user, read_only=read_only, embed_id=self.embed_id, session_identifier=session.sid[:42]
        )
        resp = self._exchange(nonce)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["grant"]

    def _rpc(self, grant, model, method, args=None, kwargs=None, extra_headers=None):
        body = {"model": model, "method": method, "args": args or [], "kwargs": kwargs or {}}
        headers = self._headers(self._token(), **{"X-Tuqui-Visitor-Grant": grant})
        headers.update(extra_headers or {})
        return self.url_open("/tuqui/rpc", data=json.dumps(body), headers=headers)

    # ─── Nonce and exchange ──────────────────────────────────────────

    def test_only_hashes_are_stored(self):
        nonce = self.Grant._issue_nonce(self.public_user, read_only=True, embed_id=self.embed_id)
        row = self.Grant.search([], limit=1)
        self.assertNotIn(nonce, (row.nonce_hash, row.grant_hash or ""))

    def test_exchange_returns_the_user_and_signs_the_answer(self):
        nonce = self._portal_nonce()
        resp = self._exchange(nonce)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["odoo_uid"], self.portal_user.id)
        self.assertFalse(data["read_only"])
        self.assertEqual(data["embed_id"], self.embed_id)
        self.assertTrue(data["grant"])
        self.assertIn("X-Tuqui-Signature", resp.headers)

    def test_a_nonce_is_redeemed_once(self):
        nonce = self._portal_nonce()
        self.assertEqual(self._exchange(nonce).status_code, 200)
        self.assertEqual(self._exchange(nonce).status_code, 410)

    def test_a_nonce_is_bound_to_its_embed(self):
        nonce = self._portal_nonce()
        self.assertEqual(self._exchange(nonce, embed_id="another-embed").status_code, 410)

    def test_an_expired_nonce_is_refused(self):
        nonce = self._portal_nonce()
        self.Grant.search([], limit=1).write({"nonce_expires_at": fields.Datetime.now() - timedelta(seconds=1)})
        self.assertEqual(self._exchange(nonce).status_code, 410)

    def test_a_nonce_expires_on_the_clock_that_wrote_it(self):
        """SQL now() is the transaction's start: a long transaction must not keep a nonce alive."""
        nonce = self._portal_nonce()
        with freeze_time(fields.Datetime.now() + timedelta(minutes=5)):
            self.assertEqual(self._exchange(nonce).status_code, 410)

    def test_the_exchange_needs_the_connection_bearer(self):
        nonce = self._portal_nonce()
        resp = self.url_open(
            "/tuqui/visitor/exchange",
            data=json.dumps({"nonce": nonce, "embed_id": self.embed_id}),
            headers=self._headers(),
        )
        self.assertEqual(resp.status_code, 401)

    def test_no_nonce_without_a_connection(self):
        self.oauth_client.write({"state": "disconnected"})
        with self.assertRaises(UserError):
            self._portal_nonce()

    def test_no_nonce_for_the_superuser(self):
        with self.assertRaises(UserError):
            self.Grant._issue_nonce(self.env["res.users"].browse(1), read_only=False, embed_id=self.embed_id)

    # ─── The page asks for a nonce ───────────────────────────────────

    def _page_nonce(self, embed_id=None):
        return self.url_open(
            "/tuqui/visitor/nonce",
            data=json.dumps({"embed_id": embed_id or self.embed_id}),
            headers={"Content-Type": "application/json"},
        )

    def _page_grant(self):
        resp = self._page_nonce()
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        exchanged = self._exchange(resp.json()["nonce"])
        self.assertEqual(exchanged.status_code, 200, exchanged.text)
        return exchanged.json()

    def test_an_anonymous_visitor_is_the_public_user_read_only(self):
        data = self._page_grant()
        self.assertTrue(data["read_only"])
        self.assertTrue(self.env["res.users"].browse(data["odoo_uid"])._is_public())
        # The site that answered travels signed, for Tuqui to check against the widget's domains.
        self.assertTrue(data["origin"].startswith("http"))

    def test_a_logged_in_portal_user_is_themselves(self):
        self.portal_user.password = "tuqui_visitor_portal"
        self.authenticate("tuqui_visitor_portal", "tuqui_visitor_portal")
        data = self._page_grant()
        self.assertEqual(data["odoo_uid"], self.portal_user.id)
        self.assertFalse(data["read_only"])

    def test_a_logged_in_employee_is_the_public_user_read_only(self):
        """A public agent never gets an employee's rights, even on their own website."""
        self.authenticate("admin", "admin")
        data = self._page_grant()
        self.assertTrue(data["read_only"])
        self.assertTrue(self.env["res.users"].browse(data["odoo_uid"])._is_public())

    def test_the_page_is_rate_limited_per_address(self):
        for _ in range(30):
            self.Grant._issue_nonce(self.public_user, read_only=True, embed_id=self.embed_id, remote_addr="127.0.0.1")
        self.assertEqual(self._page_nonce().status_code, 429)
        # Another address is not affected.
        self.Grant._issue_nonce(self.public_user, read_only=True, embed_id=self.embed_id, remote_addr="10.0.0.9")

    def test_the_page_must_name_a_widget(self):
        self.assertEqual(self._page_nonce(embed_id="not-a-widget").status_code, 400)

    def test_no_page_nonce_without_a_connection(self):
        self.oauth_client.write({"state": "disconnected"})
        self.assertEqual(self._page_nonce().status_code, 503)

    def test_no_write_nonce_for_an_employee(self):
        """An employee's rights are too broad to hand to a public agent."""
        with self.assertRaises(UserError):
            self.Grant._issue_nonce(self.env.ref("base.user_admin"), read_only=False, embed_id=self.embed_id)

    def test_the_public_visitor_has_no_name(self):
        nonce = self.Grant._issue_nonce(self.public_user, read_only=True, embed_id=self.embed_id)
        self.assertFalse(self._exchange(nonce).json()["name"])

    # ─── Gateway ─────────────────────────────────────────────────────

    def test_a_portal_visitor_runs_as_itself(self):
        grant = self._grant_for(self.portal_user)
        resp = self._rpc(grant, "res.users", "read", args=[[self.portal_user.id], ["login"]])
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["data"][0]["login"], "tuqui_visitor_portal")
        # Odoo's own rules still apply: a portal user cannot read the settings.
        resp = self._rpc(grant, "ir.config_parameter", "search_read", args=[[]], kwargs={"fields": ["key"]})
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "access_denied")
        log = self.env["tuqui.access.log"].sudo().search([], order="id desc", limit=1)
        self.assertEqual(log.acting_user_id, self.portal_user)

    def test_the_public_visitor_only_reads(self):
        grant = self._grant_for(self.public_user, read_only=True)
        resp = self._rpc(grant, "res.country", "search_count", args=[[]])
        self.assertEqual(resp.status_code, 200, resp.text)
        for method, args in (("create", [{"name": "x"}]), ("write", [[1], {"name": "x"}]), ("action_archive", [[1]])):
            resp = self._rpc(grant, "res.country", method, args=args)
            self.assertEqual(resp.status_code, 403, resp.text)
            self.assertEqual(resp.json()["error"]["code"], "read_only_mode")

    def test_a_grant_and_an_acting_uid_together_are_refused(self):
        grant = self._grant_for(self.portal_user)
        resp = self._rpc(grant, "res.partner", "search_count", args=[[]], extra_headers={"X-Tuqui-Acting-Uid": "2"})
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "visitor_grant_with_acting_uid")

    def test_an_unknown_expired_or_revoked_grant_is_refused(self):
        resp = self._rpc("not-a-grant", "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")
        grant = self._grant_for(self.portal_user)
        row = self.Grant.search([], limit=1)
        row.write({"expires_at": fields.Datetime.now() - timedelta(seconds=1)})
        self.assertEqual(self._rpc(grant, "res.partner", "search_count", args=[[]]).status_code, 403)
        row.write({"expires_at": fields.Datetime.now() + timedelta(hours=1), "revoked": True})
        self.assertEqual(self._rpc(grant, "res.partner", "search_count", args=[[]]).status_code, 403)

    def test_an_archived_user_loses_its_grant(self):
        grant = self._grant_for(self.portal_user)
        self.portal_user.active = False
        resp = self._rpc(grant, "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")

    def test_a_portal_user_turned_employee_loses_its_grant(self):
        grant = self._grant_for(self.portal_user)
        self.portal_user.group_ids = [(6, 0, [self.env.ref("base.group_user").id])]
        resp = self._rpc(grant, "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")

    def test_a_portal_nonce_needs_a_session(self):
        with self.assertRaises(UserError):
            self.Grant._issue_nonce(self.portal_user, read_only=False, embed_id=self.embed_id)

    def test_a_portal_grant_dies_with_its_session(self):
        session = self._live_session()
        grant = self._grant_for(self.portal_user, session=session)
        self.assertEqual(self._rpc(grant, "res.partner", "search_count", args=[[]]).status_code, 200)
        session_store().delete(session)
        resp = self._rpc(grant, "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")

    def test_logging_out_ends_the_portal_grant(self):
        self.portal_user.password = "tuqui_visitor_portal"
        self.authenticate("tuqui_visitor_portal", "tuqui_visitor_portal")
        grant = self._page_grant()["grant"]
        self.assertEqual(self._rpc(grant, "res.partner", "search_count", args=[[]]).status_code, 200)
        out = self.url_open("/web/session/logout", data={"csrf_token": self.csrf_token()}, allow_redirects=False)
        self.assertEqual(out.status_code, 303, out.text)
        resp = self._rpc(grant, "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")

    def test_a_new_password_ends_the_portal_grant(self):
        grant = self._grant_for(self.portal_user)
        self.assertEqual(self._rpc(grant, "res.partner", "search_count", args=[[]]).status_code, 200)
        self.portal_user.password = "a-new-password-79323"
        resp = self._rpc(grant, "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")

    def test_the_credential_check_is_each_users_own(self):
        # Odoo caches the session token by the value alone: two users must not share one.
        other = self.portal_user.copy({"login": "tuqui_visitor_portal_2"})
        other.password = "tuqui_visitor_portal_2"
        self.portal_user.password = "tuqui_visitor_portal"
        first = _credential_check(self.portal_user, "same")
        self.assertNotEqual(first, _credential_check(other, "same"))
        self.assertEqual(first, _credential_check(self.portal_user, "same"))

    def test_the_public_grant_does_not_need_a_session(self):
        grant = self._grant_for(self.public_user, read_only=True)
        self.assertEqual(self._rpc(grant, "res.country", "search_count", args=[[]]).status_code, 200)

    def test_an_empty_grant_header_is_refused(self):
        resp = self._rpc("", "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")

    def test_the_public_visitor_reads_only_the_listed_models(self):
        grant = self._grant_for(self.public_user, read_only=True)
        self.assertEqual(self._rpc(grant, "res.country", "search_count", args=[[]]).status_code, 200)
        # res.currency and res.company: Odoo lets the public read them, the list does not.
        for model in ("res.currency", "res.company", "res.groups", "res.users", "res.partner", "mail.message"):
            resp = self._rpc(grant, model, "search_read", args=[[]], kwargs={"fields": ["id"]})
            self.assertEqual(resp.status_code, 403, resp.text)
            self.assertEqual(resp.json()["error"]["code"], "model_not_allowed_for_public")
            # What else is listed depends on the installed modules.
            self.assertRegex(resp.json()["error"]["message"], r"The public reads only: .*\bres\.country\b")

    def test_the_public_visitor_only_makes_plain_reads(self):
        grant = self._grant_for(self.public_user, read_only=True)
        nested = {"name": {}, "create_uid": {"fields": {"login": {}, "email": {}, "phone": {}}}}
        calls = [
            ("web_search_read", [], {"domain": [], "specification": nested}),
            ("web_read", [[self.env.ref("base.ar").id]], {"specification": nested}),
            ("search_read", [[["create_uid.login", "!=", False]]], {"fields": ["name"]}),
            ("search_count", [[["create_uid", "any", [["login", "ilike", "a"]]]]], {}),
            # A double negation hides the leaf from a check that guesses by the shape of the list.
            ("search_count", [["!", "!", ["create_uid.login", "=like", "a%"]]], {}),
            # A text on a relational field runs the users' name search, which tries the login.
            ("search_count", [[["create_uid", "ilike", "admin"]]], {}),
            ("search_count", [[["create_uid", "=", "admin"]]], {}),
            # Starts with "search" but lists every user with their login.
            ("search_panel_select_multi_range", ["create_uid"], {"expand": True, "group_by": "login"}),
            ("read", [[self.env.ref("base.ar").id]], {"fields": ["create_uid.login"]}),
            ("read_group", [[], ["name"], ["create_uid.login"]], {}),
            ("search_read", [[]], {"fields": ["name"], "specification": nested}),
            ("search_count", [[["no_such_field", "=", 1]]], {}),
        ]
        for method, args, kwargs in calls:
            resp = self._rpc(grant, "res.country", method, args=args, kwargs=kwargs)
            self.assertEqual(resp.status_code, 403, f"{method} {args}: {resp.text}")
            self.assertEqual(resp.json()["error"]["code"], "call_not_allowed_for_public")
        # Plain reads work: values with a dot, operators, relational fields by id, a group by one.
        currency = self.env.ref("base.ARS").id
        plain = [
            ("search_read", [[["name", "ilike", "a.b"]]], {"fields": ["name", "currency_id"], "limit": 5}),
            ("search_count", [["!", "!", ["currency_id", "in", [currency]]]], {}),
            ("search_count", [["|", ["currency_id", "=", currency], ["currency_id", "=", False]]], {}),
            ("read", [[self.env.ref("base.ar").id]], {"fields": ["name", "currency_id"]}),
            ("formatted_read_group", [[], ["currency_id"], ["__count"]], {}),
            ("fields_get", [], {"attributes": ["string", "type"]}),
            ("search_count", [[]], {"context": {"lang": "en_US", "active_test": False}}),
        ]
        for method, args, kwargs in plain:
            resp = self._rpc(grant, "res.country", method, args=args, kwargs=kwargs)
            self.assertEqual(resp.status_code, 200, f"{method} {args}: {resp.text}")

    def test_the_public_context_keeps_only_the_language_and_the_time_zone(self):
        grant = self._grant_for(self.public_user, read_only=True)
        seen = {}
        Country = type(self.env["res.country"])
        original = Country.search_count

        @api.model  # the gateway calls a model method on the model, not on records
        def spy(records, *args, **kwargs):
            seen.update(records.env.context)
            return original(records, *args, **kwargs)

        with patch.object(Country, "search_count", spy):
            resp = self._rpc(
                grant, "res.country", "search_count", args=[[]], kwargs={"context": {"active_test": False, "tz": "UTC"}}
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("active_test", seen)
        self.assertEqual(seen.get("tz"), "UTC")

    def test_a_portal_visitor_may_follow_relations(self):
        grant = self._grant_for(self.portal_user)
        resp = self._rpc(
            grant,
            "res.country",
            "web_search_read",
            kwargs={"domain": [], "specification": {"name": {}, "currency_id": {"fields": {"name": {}}}}},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_a_database_opens_its_own_models_to_the_public(self):
        grant = self._grant_for(self.public_user, read_only=True)
        self.assertEqual(self._rpc(grant, "res.currency", "search_count", args=[[]]).status_code, 403)
        self.env["ir.config_parameter"].sudo().set_str("tuqui.visitor_public_models", " res.country , res.currency ")
        self.assertEqual(self._rpc(grant, "res.currency", "search_count", args=[[]]).status_code, 200)

    def test_the_public_visitor_reads_in_the_site_language(self):
        self.env["res.lang"]._activate_lang("es_AR")
        country = self.env.ref("base.ar")
        country.with_context(lang="es_AR").name = "Argentina 79323"
        grant = self._grant_for(self.public_user, read_only=True)
        Grant = type(self.env["tuqui.visitor.grant"])
        with patch.object(Grant, "_public_lang", return_value="es_AR"):
            resp = self._rpc(grant, "res.country", "read", args=[[country.id]], kwargs={"fields": ["name"]})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["data"][0]["name"], "Argentina 79323")

    def test_the_site_language_is_the_main_website_one(self):
        if "default_lang_id" not in self.env["website"]._fields:
            self.skipTest("website is not installed")
        self.env["res.lang"]._activate_lang("es_AR")
        website = self.env.ref("base.default_website")
        website.language_ids |= self.env.ref("base.lang_es_AR")
        website.default_lang_id = self.env.ref("base.lang_es_AR")
        self.assertEqual(self.env["tuqui.visitor.grant"]._public_lang(), "es_AR")

    def test_a_portal_visitor_reads_what_is_denied_to_the_public(self):
        grant = self._grant_for(self.portal_user)
        self.assertEqual(self._rpc(grant, "res.partner", "search_count", args=[[]]).status_code, 200)

    # ─── Public grant, server to server ──────────────────────────────

    def _public(self, token=None, **body):
        payload = {"challenge": "c-79323", "embed_id": self.embed_id, **body}
        return self.url_open(
            "/tuqui/visitor/public", data=json.dumps(payload), headers=self._headers(token or self._token())
        )

    def test_tuqui_gets_a_signed_public_grant(self):
        resp = self._public()
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertTrue(data["read_only"])
        self.assertFalse(data["name"])
        self.assertTrue(self.env["res.users"].browse(data["odoo_uid"])._is_public())
        self.assertEqual(data["nonce_sha256"], hashlib.sha256(b"c-79323").hexdigest())
        self.assertTrue(resp.headers.get("X-Tuqui-Signature"))
        # It reads the allowlist and nothing else.
        self.assertEqual(self._rpc(data["grant"], "res.country", "search_count", args=[[]]).status_code, 200)
        self.assertEqual(self._rpc(data["grant"], "res.partner", "search_count", args=[[]]).status_code, 403)

    def test_the_public_grant_needs_the_connection_bearer(self):
        resp = self.url_open(
            "/tuqui/visitor/public",
            data=json.dumps({"challenge": "c", "embed_id": self.embed_id}),
            headers=self._headers(),
        )
        self.assertEqual(resp.status_code, 401)

    def test_the_public_grant_needs_a_challenge(self):
        self.assertEqual(self._public(challenge="").status_code, 400)

    # ─── Identify by link ────────────────────────────────────────────

    def _login_portal(self):
        # Set once: a new password ends the person's WhatsApp links.
        if not getattr(self, "_portal_password_set", False):
            self.portal_user.password = "tuqui_visitor_portal"
            self._portal_password_set = True
        self.authenticate("tuqui_visitor_portal", "tuqui_visitor_portal")

    def test_the_login_link_goes_back_to_tuqui_with_a_nonce(self):
        self.env["ir.config_parameter"].sudo().set_str("tuqui.base_url", "https://tuqui.example")
        self._login_portal()
        resp = self.url_open(
            f"/tuqui/visitor/login?embed={self.embed_id}&state=state-79323-abcdefgh", allow_redirects=False
        )
        self.assertEqual(resp.status_code, 303, resp.text)
        location = resp.headers["Location"]
        self.assertTrue(location.startswith(f"https://tuqui.example/embed/{self.embed_id}/identity/link/complete?"))
        nonce = location.split("nonce=")[1].split("&")[0]
        data = self._exchange(nonce).json()
        self.assertEqual(data["odoo_uid"], self.portal_user.id)
        self.assertFalse(data["read_only"])

    def test_the_login_link_needs_a_state(self):
        self._login_portal()
        resp = self.url_open(f"/tuqui/visitor/login?embed={self.embed_id}&state=x", allow_redirects=False)
        self.assertEqual(resp.status_code, 404)

    def _wa_params(self, address, state, shown="", expires=None):
        """A WhatsApp login link's parameters, signed with the connection's key as Tuqui signs them."""
        client = self.env["tuqui.oauth.client"].sudo()._get_singleton()
        client._ensure_signing_key()
        expires = int(time.time()) + 900 if expires is None else expires
        sig = client._sign_outbound("\n".join(("whatsapp_login", address, shown, state)), expires)
        return {"address": address, "state": state, "shown": shown, "t": str(expires), "sig": sig}

    def _wa_url(self, address, state, shown="", expires=None):
        return f"/tuqui/whatsapp/login?{urlencode(self._wa_params(address, state, shown, expires))}"

    def _whatsapp_login(self, address="5493415551234", state="state-79323-whatsapp-1", shown=""):
        """Log in from the WhatsApp link, confirm the number, and redeem the nonce as Tuqui does."""
        self.env["ir.config_parameter"].sudo().set_str("tuqui.base_url", "https://tuqui.example")
        self._login_portal()
        page = self.url_open(self._wa_url(address, state, shown))
        self.assertIn(shown if shown.startswith("@") else f"+{shown or address}", page.text)
        csrf = page.text.split("name='csrf_token' value='")[1].split("'")[0]
        resp = self.url_open(
            "/tuqui/whatsapp/login",
            data={**self._wa_params(address, state, shown), "confirm": "1", "csrf_token": csrf},
            allow_redirects=False,
        )
        self.assertEqual(resp.status_code, 303, resp.text)
        location = resp.headers["Location"]
        self.assertTrue(location.startswith("https://tuqui.example/v1/whatsapp/identity/complete?"))
        nonce = location.split("nonce=")[1].split("&")[0]
        return self._exchange(nonce, embed_id="whatsapp").json()

    def test_a_whatsapp_link_links_the_number_once_the_person_confirms_it(self):
        data = self._whatsapp_login()
        self.assertEqual(data["odoo_uid"], self.portal_user.id)
        self.assertFalse(data["read_only"])
        self.assertEqual(data["address"], "5493415551234")
        self.assertEqual(data["address_ref"], "5493415551234")
        # Acts as the portal user, with no browser session behind it.
        self.assertEqual(self._rpc(data["grant"], "res.partner", "search_count", args=[[]]).status_code, 200)

    def test_linking_mails_the_owner_where_to_undo_it(self):
        self.portal_user.email = "joel@example.com"
        with patch.object(type(self.env["ir.mail_server"]), "send_email", autospec=True) as send:
            self._whatsapp_login()
        message = send.call_args.args[1]
        self.assertEqual(message["To"], "joel@example.com")
        self.assertIn("/tuqui/whatsapp/link", message.get_body(("html",)).get_content())

    def test_a_business_scoped_id_links_with_the_number_the_person_saw(self):
        data = self._whatsapp_login(address="US.13491208655302741918", shown="5493415551234")
        self.assertEqual(data["address"], "5493415551234")
        self.assertEqual(data["address_ref"], "US.13491208655302741918")

    def test_a_business_scoped_id_can_show_the_username(self):
        data = self._whatsapp_login(address="AR.ENT.11815799212886844830", shown="@joel.willis")
        self.assertEqual(data["address"], "@joel.willis")

    def test_showing_someone_elses_number_does_not_undo_their_link(self):
        theirs = self._whatsapp_login(address="5493415551234", state="state-79323-whatsapp-5")
        self._whatsapp_login(address="US.13491208655302741918", state="state-79323-whatsapp-6", shown="5493415551234")
        fresh = self.url_open(
            "/tuqui/visitor/link/grant",
            data=json.dumps({"link_id": theirs["link_id"], "challenge": "c-79323"}),
            headers=self._headers(self._token()),
        )
        self.assertEqual(fresh.status_code, 200, fresh.text)

    def test_the_pages_show_the_number_and_metas_id(self):
        self._whatsapp_login(address="US.13491208655302741918", shown="5493415551234")
        page = self.url_open(self._wa_url("US.13491208655302741918", "state-79323-wa-7", "5493415551234"))
        self.assertIn("+5493415551234", page.text)
        self.assertIn("US.13491208655302741918", page.text)
        listing = self.url_open("/tuqui/whatsapp/link")
        self.assertIn("+5493415551234", listing.text)
        self.assertIn("US.13491208655302741918", listing.text)

    def test_a_business_scoped_id_needs_something_to_show(self):
        self._login_portal()
        address, state = "US.13491208655302741918", "state-79323-whatsapp-4"
        self.assertEqual(self.url_open(self._wa_url(address, state)).status_code, 404)
        self.assertEqual(self.url_open(self._wa_url(address, state, "<b>x</b>")).status_code, 404)

    def test_a_forged_confirmation_links_nothing(self):
        self._login_portal()
        page = self.url_open(self._wa_url("5493415551234", "state-79323-forged-1"))
        csrf = page.text.split("name='csrf_token' value='")[1].split("'")[0]
        forged = {**self._wa_params("5493415551234", "state-79323-forged-1"), "address": "5493415559999"}
        resp = self.url_open("/tuqui/whatsapp/login", data={**forged, "confirm": "1", "csrf_token": csrf})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(self.env["tuqui.visitor.link"].sudo().search([("user_id", "=", self.portal_user.id)]))

    def test_nothing_is_linked_before_the_person_confirms(self):
        self._login_portal()
        self.url_open(self._wa_url("5493415551234", "state-79323-whatsapp-2"))
        self.assertFalse(self.env["tuqui.visitor.link"].sudo().search([("user_id", "=", self.portal_user.id)]))

    def test_a_whatsapp_link_needs_a_number_and_a_state(self):
        self._login_portal()
        self.assertEqual(self.url_open(self._wa_url("abc", "state-79323-x1")).status_code, 404)
        self.assertEqual(self.url_open(self._wa_url("5493415551234", "x")).status_code, 404)

    def test_only_a_link_tuqui_signed_opens(self):
        self._login_portal()
        address, state = "channel:42", "state-79323-signed-1"
        unsigned = self.url_open(f"/tuqui/whatsapp/login?address={address}&state={state}")
        self.assertEqual(unsigned.status_code, 404)
        forged = {**self._wa_params(address, state), "address": "channel:43"}
        self.assertEqual(self.url_open(f"/tuqui/whatsapp/login?{urlencode(forged)}").status_code, 404)
        expired = self._wa_url(address, state, expires=int(time.time()) - 1)
        self.assertEqual(self.url_open(expired).status_code, 404)
        kept_for_later = self._wa_url(address, state, expires=int(time.time()) + 7200)
        self.assertEqual(self.url_open(kept_for_later).status_code, 404)

    def test_unlinking_ends_its_grants(self):
        data = self._whatsapp_login()
        fresh = self.url_open(
            "/tuqui/visitor/link/grant",
            data=json.dumps({"link_id": data["link_id"], "challenge": "ch-2"}),
            headers=self._headers(self._token()),
        )
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertEqual(fresh.json()["nonce_sha256"], hashlib.sha256(b"ch-2").hexdigest())
        self.url_open(
            "/tuqui/visitor/link/revoke",
            data=json.dumps({"link_id": data["link_id"]}),
            headers=self._headers(self._token()),
        )
        resp = self._rpc(data["grant"], "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")
        again = self.url_open(
            "/tuqui/visitor/link/grant",
            data=json.dumps({"link_id": data["link_id"], "challenge": "ch-3"}),
            headers=self._headers(self._token()),
        )
        self.assertEqual(again.status_code, 410)

    def test_a_new_password_ends_the_whatsapp_link(self):
        data = self._whatsapp_login()
        self.portal_user.password = "a-new-password-79323"
        resp = self._rpc(data["grant"], "res.partner", "search_count", args=[[]])
        self.assertEqual(resp.json()["error"]["code"], "invalid_visitor_grant")
        again = self.url_open(
            "/tuqui/visitor/link/grant",
            data=json.dumps({"link_id": data["link_id"], "challenge": "ch-79323-pw"}),
            headers=self._headers(self._token()),
        )
        self.assertEqual(again.status_code, 410, again.text)
        self.authenticate("tuqui_visitor_portal", "a-new-password-79323")
        self.assertNotIn("+5493415551234", self.url_open("/tuqui/whatsapp/link").text)

    def test_a_new_password_ends_only_that_persons_links(self):
        other = self.portal_user.copy({"login": "tuqui_visitor_portal_3"})
        other.password = "tuqui_visitor_portal_3"
        self.portal_user.password = "tuqui_visitor_portal"
        Link = self.env["tuqui.visitor.link"].sudo()
        mine = Link._link_address(self.portal_user, "+5493415550001")
        theirs = Link._link_address(other, "+5493415550002")
        self.assertNotEqual(mine.credential_salt, theirs.credential_salt)
        self.assertTrue(mine._is_active() and theirs._is_active())
        self.portal_user.password = "a-new-password-79323"
        self.assertFalse(mine._is_active())
        self.assertTrue(theirs._is_active())

    def test_the_customer_sees_and_unlinks_their_numbers(self):
        self._whatsapp_login()
        page = self.url_open("/tuqui/whatsapp/link")
        self.assertIn("+5493415551234", page.text)
        csrf = page.text.split("name='csrf_token' value='")[1].split("'")[0]
        link_id = page.text.split("name='link_id' value='")[1].split("'")[0]
        self.url_open("/tuqui/whatsapp/link", data={"link_id": link_id, "csrf_token": csrf})
        self.assertNotIn("+5493415551234", self.url_open("/tuqui/whatsapp/link").text)

    def test_an_employee_cannot_link_a_number(self):
        self.authenticate("admin", "admin")
        resp = self.url_open(self._wa_url("5493415551234", "state-79323-whatsapp-3"))
        self.assertIn("Only customers", resp.text)

    def test_gc_drops_expired_nonces_nobody_redeemed(self):
        self._portal_nonce()
        row = self.Grant.search([], limit=1)
        row.write({"nonce_expires_at": fields.Datetime.now() - timedelta(seconds=1)})
        self.Grant._gc_old_grants()
        self.assertFalse(row.exists())

    def test_gc_keeps_live_rows(self):
        self._grant_for(self.portal_user)
        self.Grant._gc_old_grants()
        self.assertTrue(self.Grant.search([]))
