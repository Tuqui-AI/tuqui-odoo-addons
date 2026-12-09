import hashlib
import secrets
from datetime import timedelta

from odoo import api, fields, models

ACCESS_TOKEN_TTL_SECONDS = 3600  # 1 hour


class TuquiOAuthAccessToken(models.Model):
    """Access tokens issued to Tuqui by ``/tuqui/oauth/token``.

    A token is 32 random bytes. Only its SHA-256 is stored, so the database holds
    nothing that can be used as a token or to forge one: there is no signing key.
    """

    _name = "tuqui.oauth.access.token"
    _description = "Tuqui OAuth Access Token"
    _log_access = False

    token_hash = fields.Char(required=True, index=True, readonly=True)
    expires_at = fields.Datetime(required=True, index=True, readonly=True)

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @api.model
    def _issue(self):
        """Mint a token and store its hash. Returns the token, shown only to the caller."""
        self._delete_expired()
        token = secrets.token_urlsafe(32)
        self.sudo().create(
            {
                "token_hash": self._digest(token),
                "expires_at": fields.Datetime.now() + timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS),
            }
        )
        return token

    @api.model
    def _is_valid(self, token):
        """Whether ``token`` was issued here and has not expired or been revoked."""
        if not token or not isinstance(token, str):
            return False
        return bool(
            self.sudo().search(
                [("token_hash", "=", self._digest(token)), ("expires_at", ">", fields.Datetime.now())],
                limit=1,
            )
        )

    @api.model
    def _revoke_all(self):
        """Drop every token: each one stops working on its next request."""
        self.env.cr.execute("DELETE FROM tuqui_oauth_access_token")
        self.invalidate_model()

    @api.model
    def _delete_expired(self):
        self.env.cr.execute("DELETE FROM tuqui_oauth_access_token WHERE expires_at <= %s", (fields.Datetime.now(),))
        self.invalidate_model()

    @api.autovacuum
    def _gc_expired(self):
        self._delete_expired()
