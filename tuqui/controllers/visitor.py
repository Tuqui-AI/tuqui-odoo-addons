"""Who is writing to a Tuqui widget pasted on a website this database serves.

Two routes. The page asks ``/tuqui/visitor/nonce`` (same origin, with its own
cookies) for a single-use nonce bound to whoever holds the session. Tuqui then
redeems it at ``/tuqui/visitor/exchange``: only Tuqui calls that one, with the
connection's bearer, so a visitor holding their own nonce cannot redeem it. The answer is signed with the connection's
event signing key and names this database and the nonce it answers for, like
the assistant's SSO exchange: Tuqui trusts a grant only from the database it
is connected to.
"""

import hashlib
import json
import logging
import time
import uuid

from odoo import http
from odoo.exceptions import UserError
from odoo.http import Response, request

from ..models.tuqui_visitor_grant import TooManyNonces
from .oauth import verify_access_token
from .rpc import _bearer_token

_LOG = logging.getLogger(__name__)


class TuquiVisitorController(http.Controller):
    @http.route(
        "/tuqui/visitor/nonce",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    def nonce(self, **_kwargs):
        """A single-use nonce that tells Tuqui who is writing, for the widget ``embed_id``.

        A logged-in portal user gets one for themselves; anybody else, employees
        included, one for the public user, read only: a public agent never gets an
        employee's rights. Bound to the site that answered, which Tuqui checks
        against the widget's domains. No CORS header, so another site cannot read it.
        """
        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or "{}")
            embed_id = str(uuid.UUID(str(body.get("embed_id"))))
        except (ValueError, TypeError, AttributeError):
            return _json({"error": {"code": "bad_request", "message": "'embed_id' must be a widget id"}}, 400)
        user = request.env.user
        if user.share and not user._is_public():
            target, read_only = user, False
        else:
            target, read_only = _public_user(), True
        origin = request.httprequest.host_url.rstrip("/")
        try:
            nonce = (
                request.env["tuqui.visitor.grant"]
                .sudo()
                ._issue_nonce(
                    target,
                    read_only=read_only,
                    embed_id=embed_id,
                    origin=origin,
                    session_identifier=request.session.sid[:42],
                    remote_addr=request.httprequest.remote_addr,
                )
            )
        except TooManyNonces as exc:
            return _json({"error": {"code": "rate_limited", "message": str(exc)}}, 429)
        except UserError as exc:
            return _json({"error": {"code": "unavailable", "message": str(exc)}}, 503)
        return _json({"source": "odoo", "nonce": nonce}, 200)

    @http.route(
        "/tuqui/visitor/exchange",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    def exchange(self, **_kwargs):
        """Trade ``{"nonce", "embed_id"}`` for a visitor grant.

        Response::

            { "grant": "...", "expires_at": "...", "odoo_uid": 7, "name": "...",
              "read_only": false, "embed_id": "...", "origin": "https://...",
              "database_uuid": "...", "nonce_sha256": "..." }

        with ``X-Tuqui-Signature: t=<unix>,v1=<hmac>`` over ``t.body``.
        """
        env = request.env
        token = _bearer_token()
        if not token or not verify_access_token(env, token):
            return _json({"error": {"code": "unauthorized", "message": "Missing or invalid bearer token"}}, 401)
        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or "{}")
        except json.JSONDecodeError:
            return _json({"error": {"code": "bad_request", "message": "Body must be valid JSON"}}, 400)
        if not isinstance(body, dict):
            return _json({"error": {"code": "bad_request", "message": "Body must be an object"}}, 400)
        nonce = body.get("nonce")
        embed_id = body.get("embed_id")
        if not isinstance(nonce, str) or not nonce or not isinstance(embed_id, str) or not embed_id:
            return _json({"error": {"code": "bad_request", "message": "'nonce' and 'embed_id' are required"}}, 400)

        result = env["tuqui.visitor.grant"].sudo()._redeem(nonce, embed_id)
        if result is None:
            # Unknown, used, expired or for another embed: one answer for all.
            return _json({"error": {"code": "invalid_nonce", "message": "Unknown, used or expired nonce"}}, 410)

        _LOG.info("tuqui.visitor.exchange: grant issued for uid=%s embed=%s", result["odoo_uid"], embed_id)
        return _signed(env, result, nonce)

    @http.route(
        "/tuqui/visitor/public",
        type="http",
        auth="none",
        methods=["POST"],
        csrf=False,
        readonly=False,
    )
    def public(self, **_kwargs):
        """A read-only grant for the public user, for ``{"challenge", "embed_id"}``.

        Only Tuqui calls it, with the connection's bearer. Same signed answer as the
        exchange, with ``nonce_sha256`` over the challenge.
        """
        env = request.env
        token = _bearer_token()
        if not token or not verify_access_token(env, token):
            return _json({"error": {"code": "unauthorized", "message": "Missing or invalid bearer token"}}, 401)
        try:
            body = json.loads(request.httprequest.get_data(as_text=True) or "{}")
        except json.JSONDecodeError:
            body = None
        challenge = body.get("challenge") if isinstance(body, dict) else None
        embed_id = body.get("embed_id") if isinstance(body, dict) else None
        if not isinstance(challenge, str) or not isinstance(embed_id, str):
            return _json({"error": {"code": "bad_request", "message": "'challenge' and 'embed_id' are required"}}, 400)
        result = env["tuqui.visitor.grant"].sudo()._issue_public_grant(challenge, embed_id)
        if result is None:
            return _json({"error": {"code": "bad_request", "message": "Invalid challenge"}}, 400)
        return _signed(env, result, challenge)


def _signed(env, result, nonce):
    """The answer Tuqui trusts: this database, this nonce, signed with the connection's key."""
    payload = {
        **result,
        "database_uuid": env["ir.config_parameter"].sudo().get_param("database.uuid"),
        "nonce_sha256": hashlib.sha256(nonce.encode()).hexdigest(),
    }
    text = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    headers = {"Cache-Control": "no-store"}
    client = env["tuqui.oauth.client"].sudo()._get_singleton()
    if client:
        client._ensure_signing_key()
        timestamp = int(time.time())
        headers["X-Tuqui-Signature"] = f"t={timestamp},v1={client._sign_outbound(text, timestamp)}"
    return Response(text, content_type="application/json", status=200, headers=headers)


def _public_user():
    """The public user of the site that answered, the same for an anonymous visitor and an employee."""
    return request.env["tuqui.visitor.grant"]._default_public_user()


def _json(payload, status):
    return Response(
        json.dumps(payload), content_type="application/json", status=status, headers={"Cache-Control": "no-store"}
    )
