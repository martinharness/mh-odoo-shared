from urllib.parse import urlencode

from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mh_velox_payment_token_id = fields.Many2one(
        "payment.token",
        string="Velox Card to Charge",
        copy=False,
        domain="[('provider_id.code', '=', 'velox'), ('partner_id', 'child_of', partner_id)]",
        help="Saved Velox card selected by the customer or an Odoo user for charge-at-shipping.",
    )
    mh_velox_card_display = fields.Char(
        string="Selected Velox Card",
        compute="_compute_mh_velox_card_display",
        store=True,
    )
    mh_velox_card_expiry_status = fields.Selection(
        related="mh_velox_payment_token_id.mh_card_expiry_status",
        string="Card Expiry Status",
    )
    mh_velox_card_expiry_display = fields.Char(
        related="mh_velox_payment_token_id.mh_card_expiry_display",
        string="Card Expires",
    )
    mh_velox_charge_at_shipping = fields.Boolean(
        string="Charge Velox Card at Shipping",
        copy=False,
        default=False,
    )
    mh_velox_verification_state = fields.Selection(
        [
            ("not_verified", "Not Verified"),
            ("verified", "Verified"),
            ("failed", "Failed"),
        ],
        string="Velox Card Verification",
        default="not_verified",
        copy=False,
    )
    mh_velox_verification_transaction_id = fields.Char(
        string="Velox Verification Transaction ID",
        copy=False,
    )
    mh_velox_verification_void_transaction_id = fields.Char(
        string="Velox Verification Void Transaction ID",
        copy=False,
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
        "mh_velox_payment_token_id.mh_card_expiry_date",
    )
    def _compute_mh_velox_card_display(self):
        for order in self:
            token = order.mh_velox_payment_token_id
            order.mh_velox_card_display = token._mh_velox_display_name() if token else False

    @api.onchange("mh_velox_payment_token_id")
    def _onchange_mh_velox_payment_token_id(self):
        for order in self:
            order.mh_velox_charge_at_shipping = bool(order.mh_velox_payment_token_id)
            if order.mh_velox_payment_token_id and order.mh_velox_verification_state == "not_verified":
                order.mh_velox_verification_state = order.mh_velox_payment_token_id.velox_verification_state

    def _mh_velox_backend_return_url(self):
        self.ensure_one()
        return "/web#id=%s&model=sale.order&view_type=form" % self.id

    def action_mh_velox_add_card_for_order(self):
        self.ensure_one()
        partner = self.partner_id.commercial_partner_id
        query = urlencode({
            "return_url": self._mh_velox_backend_return_url(),
            "source_model": self._name,
            "source_id": self.id,
        })
        return {
            "type": "ir.actions.act_url",
            "name": "Add Payment Method",
            "url": "/odoo/velox/cards/add/%s?%s" % (partner.id, query),
            "target": "new",
        }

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
                "default_sale_order_id": self.id,
            },
        }
