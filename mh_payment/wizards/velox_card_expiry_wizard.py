from odoo import _, api, fields, models
from odoo.exceptions import UserError

MONTHS = [("%02d" % m, "%02d" % m) for m in range(1, 13)]


class MhVeloxCardExpiryWizard(models.TransientModel):
    _name = "mh.velox.card.expiry.wizard"
    _description = "Update Velox Card Expiry"

    token_id = fields.Many2one("payment.token", required=True, readonly=True)
    card_summary = fields.Char(related="token_id.mh_card_summary", string="Card")
    expiry_month = fields.Selection(MONTHS, string="New Expiry Month", required=True)
    expiry_year = fields.Integer(string="New Expiry Year", required=True,
                                 help="Four digits, e.g. 2029.")

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        token = self.env["payment.token"].browse(res.get("token_id"))
        if token:
            # A re-issued card usually keeps its month; the year is left for
            # the user to type from the new card.
            month, _year = token._mh_parse_expiry()
            if month:
                res.setdefault("expiry_month", "%02d" % month)
        return res

    def action_apply(self):
        self.ensure_one()
        token = self.token_id
        month, year = int(self.expiry_month), self.expiry_year
        if 0 <= year < 100:
            year += 2000
        if not 2000 <= year <= 2099:
            raise UserError(_("Enter the year as four digits, e.g. 2029."))
        today = fields.Date.context_today(self)
        if (year, month) < (today.year, today.month):
            raise UserError(_("%02d/%02d is already in the past.", month, year % 100))

        old = token.mh_card_expiry_display or _("none")
        token.provider_id._velox_update_vault_expiry(token, month, year)
        token.write({
            "velox_expiry_month": "%02d" % month,
            "velox_expiry_year": "%02d" % (year % 100),
        })
        new = token.mh_card_expiry_display
        partner = token.partner_id.commercial_partner_id or token.partner_id
        if partner:
            partner.message_post(body=_(
                "Velox card %(card)s: expiry updated from %(old)s to %(new)s in the Customer Vault.",
                card=token._mh_velox_card_summary(include_expiry=False),
                old=old, new=new,
            ))
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "type": "success",
                "message": _("Card expiry updated to %s in Velox.", new),
                "next": {"type": "ir.actions.act_window_close"},
            },
        }
