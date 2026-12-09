from odoo import api, fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    mh_velox_payment_token_id = fields.Many2one(
        "payment.token",
        string="Velox Card Charged",
        copy=False,
        domain="[('provider_id.code', '=', 'velox'), ('partner_id', 'child_of', partner_id)]",
    )
    mh_velox_card_display = fields.Char(
        string="Velox Card",
        compute="_compute_mh_velox_card_display",
    )
    mh_velox_charge_state = fields.Selection(
        [
            ("not_charged", "Not Charged"),
            ("charged", "Charged"),
            ("failed", "Failed"),
        ],
        string="Velox Charge Status",
        default="not_charged",
        copy=False,
    )
    mh_velox_charge_transaction_id = fields.Char(
        string="Velox Charge Transaction ID",
        copy=False,
    )
    mh_velox_charge_amount = fields.Monetary(
        string="Velox Charged Amount",
        currency_field="currency_id",
        copy=False,
    )
    mh_velox_charged_at = fields.Datetime(
        string="Velox Charged At",
        copy=False,
    )

    @api.depends(
        "mh_velox_payment_token_id",
        "mh_velox_payment_token_id.velox_card_brand",
        "mh_velox_payment_token_id.velox_card_last4",
    )
    def _compute_mh_velox_card_display(self):
        for move in self:
            token = move.mh_velox_payment_token_id
            move.mh_velox_card_display = token._mh_velox_display_name() if token else False

    def action_mh_velox_open_charge_wizard(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Charge Velox Card",
            "res_model": "mh.velox.charge.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "active_model": self._name,
                "active_id": self.id,
                "default_invoice_id": self.id,
            },
        }
