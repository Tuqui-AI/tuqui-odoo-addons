from odoo import api, fields, models


class WhatsappMessage(models.Model):
    _inherit = "whatsapp.message"

    # When it left for Meta. write_date moves with every later state (delivered,
    # read, replied), so it cannot tell a queued template sent after the customer
    # wrote from an old one they read after writing.
    tuqui_sent_at = fields.Datetime(readonly=True, copy=False)

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._tuqui_stamp_sent(vals) for vals in vals_list])

    def write(self, vals):
        res = super().write(vals)
        if vals.get("state") == "sent" and not vals.get("tuqui_sent_at"):
            # Meta's status webhook writes 'sent' again later: the first stamp stays.
            self.filtered(lambda message: not message.tuqui_sent_at).write({"tuqui_sent_at": fields.Datetime.now()})
        return res

    @staticmethod
    def _tuqui_stamp_sent(vals):
        if vals.get("state") == "sent" and not vals.get("tuqui_sent_at"):
            return {**vals, "tuqui_sent_at": fields.Datetime.now()}
        return vals
