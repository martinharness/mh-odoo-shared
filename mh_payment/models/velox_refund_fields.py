from odoo import fields, models


class SaleOrderVeloxRefundStatus(models.Model):
    _inherit = "sale.order"

    mh_velox_charge_state = fields.Selection(
        selection_add=[("refunded", "Refunded")],
        ondelete={"refunded": "set default"},
    )


class AccountMoveVeloxRefundStatus(models.Model):
    _inherit = "account.move"

    mh_velox_charge_state = fields.Selection(
        selection_add=[("refunded", "Refunded")],
        ondelete={"refunded": "set default"},
    )
