from odoo import fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    mh_velox_token_count = fields.Integer(
        string="Velox Cards",
        compute="_compute_mh_velox_token_count",
    )
    allowed_website_payment_provider_ids = fields.Many2many(
        "payment.provider",
        "mh_partner_website_payment_provider_rel",
        "partner_id",
        "provider_id",
        string="Allowed Website Payment Providers",
        domain="[('state', '!=', 'disabled')]",
        help=(
            "Legacy field kept for upgrade compatibility. Website checkout is now controlled by "
            "the customer's Sales Payment Terms."
        ),
    )

    def _compute_mh_velox_token_count(self):
        Token = self.env["payment.token"].sudo()
        for partner in self:
            commercial_partner = partner.commercial_partner_id
            partner.mh_velox_token_count = Token.search_count([
                ("provider_id.code", "=", "velox"),
                ("partner_id", "=", commercial_partner.id),
                ("active", "=", True),
            ])

    def action_mh_velox_add_card(self):
        self.ensure_one()
        partner = self.commercial_partner_id
        return {
            "type": "ir.actions.act_url",
            "name": "Add Payment Method",
            "url": "/odoo/velox/cards/add/%s" % partner.id,
            "target": "new",
        }
