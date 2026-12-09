import json
import logging

from odoo import http
from odoo.http import Response, request

from ..models.tuqui_oauth_access_token import ACCESS_TOKEN_TTL_SECONDS

_LOG = logging.getLogger(__name__)


def _issue_access_token(env):
    """Opaque random token; only its SHA-256 is kept (``tuqui.oauth.access.token``)."""
    return env["tuqui.oauth.access.token"]._issue()


def verify_access_token(env, token):
    """Return True if the token is live, otherwise None."""
    return True if env["tuqui.oauth.access.token"]._is_valid(token) else None


def _json_response(body, status=200):
    return Response(
        json.dumps(body),
        content_type="application/json",
        status=status,
    )


def _oauth_error(code, status=400, description=None):
    body = {"error": code}
    if description:
        body["error_description"] = description
    return _json_response(body, status=status)


class TuquiOAuth(http.Controller):
    """OAuth 2.0 client_credentials grant (RFC 6749 §4.4) — minimal."""

    @http.route(
        "/tuqui/oauth/token",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    def token(self, **post):
        grant_type = (post.get("grant_type") or "").strip()
        client_id = (post.get("client_id") or "").strip()
        client_secret = (post.get("client_secret") or "").strip()
        if grant_type != "client_credentials":
            return _oauth_error("unsupported_grant_type", status=400)
        if not client_id or not client_secret:
            return _oauth_error("invalid_request", status=400)
        env = request.env
        client = env["tuqui.oauth.client"].sudo()._get_singleton()
        if not client or client.client_id != client_id or not client.verify_secret(client_secret):
            _LOG.info("Tuqui OAuth: invalid credentials for client_id=%s", client_id)
            return _oauth_error("invalid_client", status=401)
        # A disconnected connection must not mint new tokens — otherwise the
        # "Disconnect" button is cosmetic (Tuqui just re-fetches a fresh token
        # on its next 401 and carries on). Exception: activation_pending=True
        # means /exchange just completed and this is the first token call of
        # the handshake — allow it through so the activation can complete.
        if client.state == "disconnected" and not client.activation_pending:
            _LOG.info("Tuqui OAuth: token refused, client disconnected (client_id=%s)", client_id)
            return _oauth_error("invalid_client", status=401, description="client_disconnected")
        # A copy still holding production's credentials must not let production's
        # Tuqui in. Once it minted its own (register_test_copy), Tuqui reaches it
        # with those to verify the copy, before the registration answer lands.
        if client.state == "copy_pending" and not client.copy_parent_client_id:
            _LOG.info("Tuqui OAuth: token refused, copy not registered yet (client_id=%s)", client_id)
            return _oauth_error("invalid_client", status=401, description="copy_not_registered")
        access_token = _issue_access_token(env)
        # First successful token after an exchange → complete the activation.
        # This is the moment Odoo marks the connection live: Tuqui proved it
        # wired its workspace correctly by successfully authenticating.
        if client.activation_pending:
            client.mark_active()
        client.touch_last_seen()
        return _json_response(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            }
        )

    @http.route(
        "/tuqui/oauth/revoke",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    def revoke(self, **post):
        """Disconnect: revokes every outstanding access token.

        Authenticated by the current ``client_secret`` so a leaked access token
        alone cannot wipe the workspace's connection.
        """
        client_id = (post.get("client_id") or "").strip()
        client_secret = (post.get("client_secret") or "").strip()
        env = request.env
        client = env["tuqui.oauth.client"].sudo()._get_singleton()
        if not client or client.client_id != client_id or not client.verify_secret(client_secret):
            return _oauth_error("invalid_client", status=401)
        # action_disconnect revokes every outstanding token and flips state to 'disconnected' — exactly what
        # the manual "Disconnect" button does, so both teardown paths are
        # identical. Called by Tuqui when the user disconnects from its side.
        client.action_disconnect()
        return _json_response({"ok": True})
