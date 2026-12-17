"""Identify a visitor by a link, when the agent needs to know who is writing.

The agent hands the person a login link. They log in here and go back to Tuqui
with a nonce, the same one the page route issues. A widget's link names the
widget; a WhatsApp link names the number, which the person sees in full and
confirms before it is linked to them. From then on Tuqui asks for grants on that
link (``/tuqui/visitor/link/*``), and the person sees and undoes their linked
numbers at ``/tuqui/whatsapp/link``.
"""

import hmac
import json
import logging
import re
import time
import uuid
from urllib.parse import urlencode

from markupsafe import escape
from odoo import _, http
from odoo.http import request

from ..models.tuqui_visitor_grant import TooManyNonces
from .oauth import verify_access_token
from .rpc import _bearer_token
from .visitor import _json, _public_user, _signed

_LOG = logging.getLogger(__name__)
_STATE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
# A number, an Odoo WhatsApp chat, or Meta's business-scoped user id (``US.1349…``, ``US.ENT.1181…``).
_ADDRESS = re.compile(r"^(\d{6,20}|channel:\d{1,12}|[A-Z]{2}(\.[A-Za-z0-9]{1,128}){1,2})$")
# What the person sees for a business-scoped id: their number, or their WhatsApp username.
_SHOWN = re.compile(r"^(\d{6,20}|@[A-Za-z0-9._]{1,64})$")
# Tuqui's links live 15 minutes; this leaves room for clock skew, not for a link kept for later.
_LINK_MAX_TTL_SECONDS = 3600


class TuquiVisitorLinkController(http.Controller):
    @http.route("/tuqui/visitor/login", type="http", auth="user", methods=["GET"], readonly=False)
    def login(self, embed=None, state=None, **_kwargs):
        """Back to the Tuqui widget that sent the person here, with a nonce for whoever logged in."""
        try:
            # ``embed``, not ``embed_id``: the agent writes this link in markdown, where "_" can turn into italics.
            embed_id = str(uuid.UUID(str(embed)))
        except (ValueError, TypeError):
            raise request.not_found()
        if not state or not _STATE.match(state):
            raise request.not_found()
        user = request.env.user
        if user.share and not user._is_public():
            target, read_only = user, False
        else:
            target, read_only = _public_user(), True
        nonce = _nonce(target, read_only=read_only, embed_id=embed_id, session_identifier=request.session.sid[:42])
        if not isinstance(nonce, str):
            return nonce
        return _back_to_tuqui(f"/embed/{embed_id}/identity/link/complete", state, nonce)

    @http.route("/tuqui/whatsapp/login", type="http", auth="user", methods=["GET", "POST"], readonly=False)
    def whatsapp_login(self, address=None, state=None, shown=None, confirm=None, t=None, sig=None, **_kwargs):
        """The person logs in from a WhatsApp link, sees their number (or username) and confirms it is theirs.

        A business-scoped id means nothing to a person, so it comes with ``shown``; Tuqui
        checks on the way back that what was shown is what it sent. Only a link Tuqui
        signed opens: otherwise anybody could read a chat's number, or link it to themselves.
        """
        if not state or not _STATE.match(state) or not address or not _ADDRESS.match(address):
            raise request.not_found()
        scoped = _scoped(address)
        if (scoped and not shown) or (shown and not _SHOWN.match(shown)):
            raise request.not_found()
        if not _signed_by_tuqui(address, shown, state, t, sig):
            raise request.not_found()
        shown = shown if scoped else None
        user = request.env.user
        Link = request.env["tuqui.visitor.link"].sudo()
        if not user.share or user._is_public():
            return _page(_("Only customers can link a WhatsApp number."))
        number = _shown(shown or Link._full_address(address))
        if request.httprequest.method != "POST" or confirm != "1":
            return _page(
                _("Link WhatsApp %(number)s to %(name)s?", number=number, name=user.name),
                _("From then on, the assistant answers this number as you."),
                note=_("WhatsApp ID: %(id)s", id=address) if scoped else None,
                form=[
                    ("address", address),
                    ("state", state),
                    ("shown", shown or ""),
                    ("t", t),
                    ("sig", sig),
                    ("confirm", "1"),
                ],
                button=_("Yes, it's my number"),
            )
        link = Link._link_address(user, address, shown=shown)
        if not link:
            return _page(_("We could not link this number."))
        nonce = _nonce(user, read_only=False, embed_id="whatsapp", link=link)
        if not isinstance(nonce, str):
            return nonce
        _LOG.info("tuqui.visitor.link: whatsapp linked to uid=%s", user.id)
        return _back_to_tuqui("/v1/whatsapp/identity/complete", state, nonce)

    @http.route("/tuqui/whatsapp/link", type="http", auth="user", methods=["GET", "POST"], readonly=False)
    def whatsapp_link(self, link_id=None, **_kwargs):
        """The numbers linked to the person, and a way to undo each one."""
        user = request.env.user
        Link = request.env["tuqui.visitor.link"].sudo()
        if not user.share or user._is_public():
            return _page(_("Only customers can link a WhatsApp number."))
        if request.httprequest.method == "POST" and str(link_id or "").isdigit():
            Link.search([("id", "=", int(link_id)), ("user_id", "=", user.id)])._revoke()
        links = Link.search([("user_id", "=", user.id), ("linked_at", "!=", False), ("revoked_at", "=", False)])
        links = links.filtered(lambda link: link._is_active())
        if not links:
            return _page(_("Your WhatsApp"), _("No number is linked to your user."))
        return _page(
            _("Your WhatsApp"),
            _("The assistant answers these numbers as you."),
            rows=[
                (link.id, _shown(link.address), link.address_ref if _scoped(link.address_ref) else None)
                for link in links
            ],
        )

    @http.route("/tuqui/visitor/link/grant", type="http", auth="none", methods=["POST"], csrf=False, readonly=False)
    def grant(self, **_kwargs):
        """Tuqui: ``{"link_id", "challenge"}`` → a fresh grant while the link lives, signed."""
        body = _tuqui_body()
        if not isinstance(body, dict):
            return body
        link = _link(body)
        result = request.env["tuqui.visitor.grant"].sudo()._issue_link_grant(link, body.get("challenge"))
        if result is None:
            return _json({"error": {"code": "link_revoked", "message": "The link is gone"}}, 410)
        return _signed(request.env, result, body["challenge"])

    @http.route("/tuqui/visitor/link/revoke", type="http", auth="none", methods=["POST"], csrf=False, readonly=False)
    def revoke(self, **_kwargs):
        """Tuqui: ``{"link_id"}`` → the person unlinked from the chat."""
        body = _tuqui_body()
        if not isinstance(body, dict):
            return body
        _link(body)._revoke()
        return _json({"ok": True}, 200)


def _nonce(user, *, read_only, embed_id, session_identifier=None, link=None):
    """A nonce for ``user``, or the response that explains why there is none."""
    try:
        return (
            request.env["tuqui.visitor.grant"]
            .sudo()
            ._issue_nonce(
                user,
                read_only=read_only,
                embed_id=embed_id,
                origin=request.httprequest.host_url.rstrip("/"),
                session_identifier=session_identifier,
                remote_addr=request.httprequest.remote_addr,
                link=link,
            )
        )
    except TooManyNonces:
        return _page(_("Too many attempts. Try again in a minute."))
    except Exception:  # noqa: BLE001 - not connected: nothing to go back to
        return _page(_("The assistant is not connected to this site right now."))


def _signed_by_tuqui(address, shown, state, expires, signature):
    """Whether Tuqui signed this WhatsApp link with the connection's key, and it has not expired."""
    try:
        expires = int(expires)
    except (TypeError, ValueError):
        return False
    now = int(time.time())
    if not signature or not now <= expires <= now + _LINK_MAX_TTL_SECONDS:
        return False
    client = request.env["tuqui.oauth.client"].sudo()._get_singleton()
    if not client:
        return False
    try:
        expected = client._sign_outbound("\n".join(("whatsapp_login", address, shown or "", state)), expires)
    except ValueError:
        # No signing key yet: Tuqui could not have signed this either.
        return False
    return hmac.compare_digest(expected, str(signature))


def _back_to_tuqui(path, state, nonce):
    """To the Tuqui this database is connected to, never to an address that came in the request."""
    base = request.env["tuqui.oauth.client"].sudo()._get_tuqui_base_url()
    return request.redirect(f"{base}{path}?{urlencode({'state': state, 'nonce': nonce})}", local=False)


def _tuqui_body():
    """The JSON body of a call only Tuqui makes, or the error response."""
    token = _bearer_token()
    if not token or not verify_access_token(request.env, token):
        return _json({"error": {"code": "unauthorized", "message": "Missing or invalid bearer token"}}, 401)
    try:
        body = json.loads(request.httprequest.get_data(as_text=True) or "{}")
    except json.JSONDecodeError:
        body = None
    if not isinstance(body, dict):
        return _json({"error": {"code": "bad_request", "message": "Body must be an object"}}, 400)
    return body


def _link(body):
    link_id = body.get("link_id")
    Link = request.env["tuqui.visitor.link"].sudo()
    return Link.browse(int(link_id)).exists() if isinstance(link_id, int) else Link.browse()


def _scoped(address):
    """Meta's business-scoped id, as opposed to a number or an Odoo WhatsApp chat."""
    return bool(address) and not address.isdigit() and not address.startswith("channel:")


def _shown(address):
    return f"+{address}" if (address or "").isdigit() else (address or "")


# The same card as Tuqui's return pages, so the whole way from the chat and back looks like one thing.
_PAGE_CSS = (
    "*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
    "padding:24px;background:#f6f4ef;color:#1f2a24;font:16px/1.5 system-ui,-apple-system,'Segoe UI',sans-serif}"
    "main{width:100%;max-width:26rem;background:#fff;border:1px solid #e4e0d6;border-radius:16px;padding:28px 24px;"
    "box-shadow:0 1px 2px rgba(31,42,36,.06)}h1{margin:0 0 8px;font-size:1.3rem;line-height:1.3}"
    "p{margin:0 0 20px;color:#59645d}form{margin:0}button{width:100%;padding:.75rem 1rem;border:0;border-radius:10px;"
    "background:#3f5e4e;color:#fff;font:inherit;font-weight:600;cursor:pointer}button:hover{background:#344e41}"
    "ul{list-style:none;margin:0;padding:0}li{display:flex;justify-content:space-between;align-items:center;gap:12px;"
    "padding:12px 0;border-top:1px solid #e4e0d6}li form{flex:none}li button{width:auto;padding:0;background:none;"
    "color:#3f5e4e;font-weight:500}li button:hover{background:none;text-decoration:underline}"
    ".note{margin:-12px 0 20px;font-size:.85rem;color:#7a847e;word-break:break-all}"
    "li small{display:block;font-size:.8rem;color:#7a847e;word-break:break-all}"
)


def _page(title, text=None, *, note=None, form=None, button=None, rows=None):
    """A small page of its own: these routes do not depend on the website module."""
    csrf = escape(request.csrf_token())
    parts = [f"<h1>{escape(title)}</h1>"]
    if text:
        parts.append(f"<p>{escape(text)}</p>")
    if note:
        parts.append(f"<p class='note'>{escape(note)}</p>")
    if form:
        hidden = "".join(f"<input type='hidden' name='{escape(k)}' value='{escape(v)}'/>" for k, v in form)
        parts.append(
            f"<form method='post'><input type='hidden' name='csrf_token' value='{csrf}'/>{hidden}"
            f"<button type='submit'>{escape(button)}</button></form>"
        )
    if rows:
        items = "".join(
            f"<li><span>{escape(number)}"
            + (f"<small>{escape(_('WhatsApp ID: %(id)s', id=scoped_id))}</small>" if scoped_id else "")
            + "</span><form method='post'>"
            f"<input type='hidden' name='csrf_token' value='{csrf}'/>"
            f"<input type='hidden' name='link_id' value='{link_id}'/>"
            f"<button type='submit'>{escape(_('Unlink'))}</button></form></li>"
            for link_id, number, scoped_id in rows
        )
        parts.append(f"<ul>{items}</ul>")
    lang = escape((request.env.lang or "en_US").split("_")[0])
    html = (
        f"<!doctype html><html lang='{lang}'><head><meta charset='utf-8'/>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'/>"
        f"<title>{escape(title)}</title><style>{_PAGE_CSS}</style></head>"
        f"<body><main>{''.join(parts)}</main></body></html>"
    )
    return request.make_response(
        html, headers=[("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store")]
    )
