import logging
import secrets

from markupsafe import escape
from odoo import _, api, fields, models

from .tuqui_visitor_grant import _credential_check

_LOG = logging.getLogger(__name__)


class TuquiVisitorLink(models.Model):
    """A channel address (a WhatsApp number) a portal user linked to themselves.

    The agent sends the person a login link when it needs to know who they are;
    they log in here, see the full address and confirm it is theirs. From then
    on Tuqui asks for grants on this link, with no browser session behind them,
    until the person or Tuqui unlinks it.
    """

    _name = "tuqui.visitor.link"
    _description = "Tuqui Visitor Link"
    _order = "id desc"

    user_id = fields.Many2one("res.users", required=True, readonly=True, ondelete="cascade", index=True)
    channel = fields.Selection([("whatsapp", "WhatsApp")], required=True, readonly=True, default="whatsapp")
    address = fields.Char(
        readonly=True, help="What the person confirmed: their full WhatsApp number, or their username."
    )
    address_ref = fields.Char(
        readonly=True,
        help="The address as Tuqui named it in the link (Meta's business-scoped id, a number, or the Odoo chat "
        "it came from). Tuqui checks it against the conversation that asked, so a link for another chat links nothing.",
    )
    linked_at = fields.Datetime(readonly=True)
    credential_check = fields.Char(
        readonly=True,
        copy=False,
        help="Changes when the owner's login, password or active flag change: a new password ends the link.",
    )
    credential_salt = fields.Char(
        readonly=True, copy=False, groups="base.group_system", help="This link's own value for the check above."
    )
    revoked_at = fields.Datetime(readonly=True)

    @api.model
    def _link_address(self, user, address: str, shown: str | None = None):
        """Link ``address`` to ``user``, who just confirmed it is theirs while logged in.

        ``shown`` is what the person saw for a business-scoped id (number or username).
        One person per chat: linking it again moves it. Only the chat counts, not what
        was shown: a link edited to show someone else's number must not undo theirs.
        The owner gets the "Wasn't you?" mail with what they confirmed.
        """
        address_ref = (address or "").strip()
        address = (shown or "").strip() or self._full_address(address_ref)
        if not address or not user.share or user._is_public() or not user.active:
            return self.browse()
        self.sudo().search([("address_ref", "=", address_ref), ("revoked_at", "=", False)]).write(
            {"revoked_at": fields.Datetime.now()}
        )
        salt = secrets.token_hex(16)
        link = self.sudo().create(
            {
                "user_id": user.id,
                "address": address,
                "address_ref": address_ref,
                "linked_at": fields.Datetime.now(),
                "credential_salt": salt,
                "credential_check": _credential_check(user, f"link:{salt}"),
            }
        )
        link._tell_the_owner()
        return link

    @api.model
    def _full_address(self, address: str) -> str:
        """A chat that comes through Odoo's WhatsApp names its channel: the number is on the channel."""
        if not address.startswith("channel:") or "discuss.channel" not in self.env:
            return address
        ref = address.split(":", 1)[1]
        channel = self.env["discuss.channel"].sudo().browse(int(ref)).exists() if ref.isdigit() else None
        number = channel and "whatsapp_number" in channel._fields and channel.whatsapp_number
        return "".join(ch for ch in number if ch.isdigit()) if number else address

    def _is_active(self) -> bool:
        self.ensure_one()
        return (
            bool(self.linked_at)
            and not self.revoked_at
            and self.user_id.active
            and self.user_id.share
            and bool(self.sudo().credential_salt)
            and self.credential_check == _credential_check(self.user_id, f"link:{self.sudo().credential_salt}")
        )

    def _revoke(self):
        self.filtered(lambda link: not link.revoked_at).sudo().write({"revoked_at": fields.Datetime.now()})

    def _tell_the_owner(self):
        """The "¿No fuiste vos?" mail: the full address, and where to undo it."""
        self.ensure_one()
        user = self.user_id
        email = user.email or (user.login if "@" in (user.login or "") else False)
        if not email:
            return
        base = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "").rstrip("/")
        number = f"+{self.address}" if self.address.isdigit() else self.address
        body = _(
            "<p>Your WhatsApp number <b>%(number)s</b> was linked to your user: from now on the assistant answers "
            "it as you.</p><p>Wasn't you? <a href='%(url)s'>Unlink it here</a>.</p>",
            number=escape(number),
            url=escape(f"{base}/tuqui/whatsapp/link"),
        )
        server = self.env["ir.mail_server"].sudo()
        company = user.company_id or self.env.company
        message = server._build_email__(
            email_from=company.email or f"noreply@{(base.split('//')[-1] or 'localhost').split('/')[0]}",
            email_to=[email],
            subject=_("Your WhatsApp number was linked"),
            body=body,
            subtype="html",
        )
        try:
            server.send_email(message)
        except Exception:
            _LOG.exception("tuqui.visitor.link: could not send the linking notice to user %s", user.id)
