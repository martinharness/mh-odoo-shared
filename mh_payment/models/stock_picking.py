from urllib.parse import urlencode

from odoo import fields, models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    mh_velox_payment_token_id = fields.Many2one(
        related="sale_id.mh_velox_payment_token_id",
        string="Velox Card to Charge",
        readonly=True,
        store=True,
    )
    mh_velox_card_display = fields.Char(
        related="sale_id.mh_velox_card_display",
        string="Selected Velox Card",
        readonly=True,
        store=True,
    )
    mh_velox_charge_at_shipping = fields.Boolean(
        related="sale_id.mh_velox_charge_at_shipping",
        string="Charge Velox Card at Shipping",
        readonly=True,
        store=True,
    )
    mh_velox_verification_state = fields.Selection(
        related="sale_id.mh_velox_verification_state",
        string="Velox Card Verification",
        readonly=True,
        store=True,
    )
    mh_velox_charge_state = fields.Selection(
        related="sale_id.mh_velox_charge_state",
        string="Velox Charge Status",
        readonly=True,
        store=True,
    )
    mh_velox_charge_transaction_id = fields.Char(
        related="sale_id.mh_velox_charge_transaction_id",
        string="Velox Charge Transaction ID",
        readonly=True,
        store=True,
    )
    mh_velox_currency_id = fields.Many2one(
        related="sale_id.currency_id",
        string="Velox Currency",
        readonly=True,
        store=True,
    )
    mh_velox_charge_amount = fields.Monetary(
        related="sale_id.mh_velox_charge_amount",
        string="Velox Charged Amount",
        readonly=True,
        store=True,
        currency_field="mh_velox_currency_id",
    )
    mh_velox_charged_at = fields.Datetime(
        related="sale_id.mh_velox_charged_at",
        string="Velox Charged At",
        readonly=True,
        store=True,
    )

    def _mh_velox_backend_return_url(self):
        self.ensure_one()
        return "/web#id=%s&model=stock.picking&view_type=form" % self.id

    def action_mh_velox_add_card_for_picking(self):
        self.ensure_one()
        if not self.sale_id:
            return False
        partner = self.sale_id.partner_id.commercial_partner_id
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
        if not self.sale_id:
            return False
        return {
            "type": "ir.actions.act_window",
            "name": "Charge Velox Card",
            "res_model": "mh.velox.charge.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "active_model": self._name,
                "active_id": self.id,
                "default_picking_id": self.id,
                "default_sale_order_id": self.sale_id.id,
            },
        }
