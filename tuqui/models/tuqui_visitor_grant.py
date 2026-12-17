import hashlib
import secrets

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import UserError
from odoo.http.session import session_store
from odoo.tools.misc import consteq

from .tuqui_oauth_client import CONNECTED_STATES

# A nonce only has to survive the page asking for it and Tuqui redeeming it.
_NONCE_TTL_SECONDS = 90
# How long Tuqui may act as the visitor: the life of the widget session.
_GRANT_TTL_HOURS = 6
_GC_RETENTION_DAYS = 7
# The public user reads only what a site publishes, and only these models: Odoo's
# access rights let it read much more for the site's own pages, which filter.
# A database adds its own in the ``tuqui.visitor_public_models`` system parameter.
_PUBLIC_MODELS = frozenset({"product.template", "product.public.category", "event.event", "blog.blog", "blog.post"})
_PUBLIC_MODELS_PARAM = "tuqui.visitor_public_models"
# Nonces one address may ask for per minute. The widget asks once per conversation.
_NONCE_RATE_PER_MINUTE = 30


class TooManyNonces(UserError):
    pass


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _credential_check(user, salt: str) -> str:
    # Odoo's session token is an HMAC keyed by the user's login, password and active
    # flag; over a value of our own it tells whether any of them changed. Odoo caches
    # it by that value alone, so the value names the user and is never shared.
    return _digest(user.sudo()._compute_session_token(f"tuqui.visitor:{user.id}:{salt}") or "")


class TuquiVisitorGrant(models.Model):
    """Who a visitor of a published Tuqui agent is, as this database vouches for it.

    The page that frames the widget asks this module for a single-use nonce
    bound to a user: a logged-in portal user, or the public user for anybody
    else (anonymous visitors and employees alike), and to the site that answered. Tuqui redeems the nonce server to server and gets back
    an opaque grant, which it sends on every gateway call of that conversation.
    The gateway resolves the user from the grant, never from a uid the caller
    names, so Tuqui can only act as somebody this database handed it.

    Only hashes are stored: a row read from the database cannot be replayed.
    """

    _name = "tuqui.visitor.grant"
    _description = "Tuqui Visitor Grant"
    _order = "id desc"

    nonce_hash = fields.Char(required=True, index=True, readonly=True)
    nonce_expires_at = fields.Datetime(required=True, readonly=True)
    nonce_consumed_at = fields.Datetime(readonly=True)
    grant_hash = fields.Char(index=True, readonly=True)
    expires_at = fields.Datetime(readonly=True, index=True)
    revoked = fields.Boolean(readonly=True)
    user_id = fields.Many2one("res.users", required=True, readonly=True, ondelete="cascade")
    read_only = fields.Boolean(readonly=True)
    embed_id = fields.Char(required=True, readonly=True)
    origin = fields.Char(readonly=True, help="The site (scheme://host[:port]) the visitor asked from.")
    remote_addr = fields.Char(readonly=True, index=True, help="Who asked for the nonce, to cap the rate.")
    credential_check = fields.Char(
        readonly=True,
        help="Changes when the portal user's login, password or active flag change, like Odoo's session token.",
    )
    link_id = fields.Many2one(
        "tuqui.visitor.link",
        readonly=True,
        ondelete="cascade",
        help="A grant asked on a linked channel address: it lives as long as the link, not a session.",
    )
    session_identifier = fields.Char(
        readonly=True,
        help="The Odoo session the portal user asked from, as res.device stores it (the first 42 "
        "characters of the sid). The grant dies with that session.",
    )

    @api.model
    def _issue_nonce(
        self,
        user,
        *,
        read_only: bool,
        embed_id: str,
        origin: str | None = None,
        session_identifier: str | None = None,
        remote_addr: str | None = None,
        link=None,
    ) -> str:
        """Mint a nonce for ``user`` on ``embed_id``. Callers decide who the user is.

        Only a portal user may act: an employee's rights are too broad to hand to
        a public agent, so for them callers mint a read-only nonce for the public user.
        A portal user's grant is tied to the Odoo session that asked for it: when
        they log out, it stops working. With ``link`` (a channel address the person
        just linked) it is tied to the link instead, which outlives the session.

        Raises:
            UserError: the companion is not connected, the user is the superuser,
                an internal user asks for more than reading, a portal user
                asks without a session, or ``remote_addr`` asked too often.
        """
        client = self.env["tuqui.oauth.client"].sudo()._get_singleton()
        if not client or client.state not in CONNECTED_STATES:
            raise UserError(_("Tuqui is not connected to this database."))
        if not user or user.id == SUPERUSER_ID:
            raise UserError(_("This user cannot talk to a Tuqui agent."))
        if not read_only and not user.share:
            raise UserError(_("Only portal users can act through a published Tuqui agent."))
        if not read_only and not session_identifier and not link:
            raise UserError(_("A portal user needs a session to talk to a Tuqui agent."))
        if remote_addr and self._too_many_nonces(remote_addr):
            raise TooManyNonces(_("Too many requests. Try again in a minute."))
        nonce = secrets.token_urlsafe(48)
        nonce_hash = _digest(nonce)
        self.sudo().create(
            {
                "nonce_hash": nonce_hash,
                "nonce_expires_at": fields.Datetime.add(fields.Datetime.now(), seconds=_NONCE_TTL_SECONDS),
                "user_id": user.id,
                "read_only": read_only,
                "embed_id": embed_id,
                "origin": origin,
                "session_identifier": False if read_only or link else session_identifier,
                "credential_check": False if read_only else _credential_check(user, nonce_hash),
                "remote_addr": remote_addr,
                "link_id": link.id if link else False,
            }
        )
        return nonce

    @api.model
    def _too_many_nonces(self, remote_addr: str) -> bool:
        since = fields.Datetime.subtract(fields.Datetime.now(), minutes=1)
        recent = self.sudo().search_count(
            [("remote_addr", "=", remote_addr), ("create_date", ">", since)], limit=_NONCE_RATE_PER_MINUTE
        )
        return recent >= _NONCE_RATE_PER_MINUTE

    @api.model
    def _redeem(self, nonce: str, embed_id: str) -> dict | None:
        """Trade a nonce for a grant, once. None when unknown, used, expired or for another embed.

        The consume is a single guarded UPDATE, so two concurrent redeems
        cannot both win.
        """
        nonce = (nonce or "").strip()
        if not nonce or not embed_id:
            return None
        grant = secrets.token_urlsafe(48)
        # The same clock that wrote ``nonce_expires_at``: SQL ``now()`` is the
        # transaction's start, which a long transaction leaves behind.
        now = fields.Datetime.now()
        self.env["tuqui.visitor.grant"].flush_model()
        self.env.cr.execute(
            """
            UPDATE tuqui_visitor_grant
               SET nonce_consumed_at = %s,
                   grant_hash = %s,
                   expires_at = %s
             WHERE nonce_hash = %s
               AND embed_id = %s
               AND nonce_consumed_at IS NULL
               AND nonce_expires_at > %s
            RETURNING id
            """,
            (now, _digest(grant), fields.Datetime.add(now, hours=_GRANT_TTL_HOURS), _digest(nonce), embed_id, now),
        )
        row = self.env.cr.fetchone()
        if not row:
            return None
        self.invalidate_model()
        record = self.sudo().browse(row[0])
        return {
            "grant": grant,
            "expires_at": fields.Datetime.to_string(record.expires_at),
            "odoo_uid": record.user_id.id,
            # The public user is nobody: its name would only tell the model a lie.
            "name": False if record.read_only else record.user_id.name,
            "read_only": record.read_only,
            "embed_id": record.embed_id,
            "origin": record.origin or False,
            "link_id": record.link_id.id or False,
            "address": record.link_id.address or False,
            "address_ref": record.link_id.address_ref or False,
        }

    @api.model
    def _issue_public_grant(self, challenge: str, embed_id: str) -> dict | None:
        """A read-only grant for the public user, asked server to server by Tuqui.

        For a visitor nobody identified on any of the agent's channels: there is no
        page and no session to vouch for, and the public user is nobody, so Tuqui
        names the publication and a challenge the signed answer has to echo.
        """
        challenge = (challenge or "").strip()
        if not challenge or len(challenge) > 256 or not embed_id:
            return None
        user = self._default_public_user()
        grant = secrets.token_urlsafe(48)
        now = fields.Datetime.now()
        record = self.sudo().create(
            {
                "nonce_hash": _digest(challenge),
                "nonce_expires_at": now,
                "nonce_consumed_at": now,
                "grant_hash": _digest(grant),
                "expires_at": fields.Datetime.add(now, hours=_GRANT_TTL_HOURS),
                "user_id": user.id,
                "read_only": True,
                "embed_id": embed_id,
            }
        )
        return {
            "grant": grant,
            "expires_at": fields.Datetime.to_string(record.expires_at),
            "odoo_uid": user.id,
            "name": False,
            "read_only": True,
            "embed_id": embed_id,
            "origin": False,
        }

    @api.model
    def _issue_link_grant(self, link, challenge: str) -> dict | None:
        """A grant for the owner of an active link, asked server to server by Tuqui."""
        challenge = (challenge or "").strip()
        if not link or not link._is_active() or not challenge or len(challenge) > 256:
            return None
        user = link.user_id
        grant = secrets.token_urlsafe(48)
        now = fields.Datetime.now()
        nonce_hash = _digest(challenge)
        record = self.sudo().create(
            {
                "nonce_hash": nonce_hash,
                "nonce_expires_at": now,
                "nonce_consumed_at": now,
                "grant_hash": _digest(grant),
                "expires_at": fields.Datetime.add(now, hours=_GRANT_TTL_HOURS),
                "user_id": user.id,
                "read_only": False,
                "embed_id": f"link:{link.id}",
                "link_id": link.id,
                "credential_check": _credential_check(user, nonce_hash),
            }
        )
        return {
            "grant": grant,
            "expires_at": fields.Datetime.to_string(record.expires_at),
            "odoo_uid": user.id,
            "name": user.name,
            "read_only": False,
            "embed_id": record.embed_id,
            "origin": False,
            "link_id": link.id,
        }

    @api.model
    def _main_website(self):
        """The website of the request, or the main one: the record exists in every Odoo 20 database."""
        website = self.env.website or self.env.ref("base.default_website", raise_if_not_found=False)
        return (website or self.env["website"]).sudo()

    @api.model
    def _default_public_user(self):
        """The public user of the main website, or Odoo's when there is none."""
        return self._main_website().user_id or self.env.ref("base.public_user")

    @api.model
    def _public_lang(self) -> str | None:
        """The language a public grant reads in: the site's, which is what the visitor sees."""
        website = self._main_website()
        # The language is a field of the website app, not of the base record.
        if "default_lang_id" in website._fields and website.default_lang_id:
            return website.default_lang_id.code
        return None

    @api.model
    def _resolve(self, grant: str):
        """The live grant record for ``grant``, or an empty recordset."""
        grant = (grant or "").strip()
        if not grant:
            return self.browse()
        record = self.sudo().search(
            [
                ("grant_hash", "=", _digest(grant)),
                ("revoked", "=", False),
                ("expires_at", ">", fields.Datetime.now()),
            ],
            limit=1,
        )
        if not record or record.user_id.id == SUPERUSER_ID:
            return self.browse()
        # The public user is inactive by design; anybody else must still be active.
        if not record.read_only and not record.user_id.active:
            return self.browse()
        # A portal user promoted to employee after the grant was issued.
        if not record.read_only and not record.user_id.share:
            return self.browse()
        if record.link_id:
            if not record.link_id._is_active():
                return self.browse()
        elif not record.read_only and not self._session_alive(record.session_identifier):
            return self.browse()
        # A new password logs the user out of Odoo; it ends the grant too.
        if not record.read_only and not consteq(
            record.credential_check or "", _credential_check(record.user_id, record.nonce_hash)
        ):
            return self.browse()
        return record

    @api.model
    def _session_alive(self, session_identifier: str | None) -> bool:
        """Whether the Odoo session is still there. Logout and login rotate the sid,
        and an idle session is vacuumed: either way its file is gone."""
        if not session_identifier:
            return False
        store = session_store()
        return not store.get_missing_session_identifiers([session_identifier])

    @api.model
    def _public_models(self) -> frozenset:
        """The models the public visitor may read: the published ones, plus the database's own."""
        extra = self.env["ir.config_parameter"].sudo().get_str(_PUBLIC_MODELS_PARAM)
        return _PUBLIC_MODELS | {name.strip() for name in extra.split(",") if name.strip()}

    def _allows_public_model(self, model_name: str) -> bool:
        """Whether this grant's public user may read ``model_name``: on the list, and Odoo's access rights agree."""
        self.ensure_one()
        if model_name not in self._public_models() or model_name not in self.env:
            return False
        return self.env[model_name].with_user(self.user_id).has_access("read")

    @api.model
    def _gc_old_grants(self):
        """Drop nonces nobody redeemed as soon as they expire, and grants a while after."""
        now = fields.Datetime.now()
        cutoff = fields.Datetime.subtract(now, days=_GC_RETENTION_DAYS)
        stale = self.sudo().search(
            [
                "|",
                "&",
                ("grant_hash", "=", False),
                ("nonce_expires_at", "<", now),
                ("expires_at", "<", cutoff),
            ]
        )
        stale.unlink()
