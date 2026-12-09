from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mh_payfacto_terminal_payment_method_id = fields.Many2one(
        "pos.payment.method",
        string="PayFacto / 360 Terminal Method",
        copy=False,
        domain=[("use_payment_terminal", "=", "payfacto")],
    )
    mh_payfacto_charge_state = fields.Selection(
        [
            ("not_charged", "Not Charged"),
            ("charged", "Charged"),
            ("refunded", "Refunded"),
            ("failed", "Failed"),
        ],
        string="Terminal Charge Status",
        default="not_charged",
        copy=False,
    )
    mh_payfacto_charge_transaction_id = fields.Char(
        string="Terminal Transaction ID",
        copy=False,
    )
    mh_payfacto_charge_auth_code = fields.Char(
        string="Terminal Auth Code",
        copy=False,
    )
    mh_payfacto_charge_amount = fields.Monetary(
        string="Terminal Charged Amount",
        currency_field="currency_id",
        copy=False,
    )
    mh_payfacto_charged_at = fields.Datetime(
        string="Terminal Charged At",
        copy=False,
    )
    mh_payfacto_latest_response = fields.Text(
        string="Latest PayFacto / 360 Response",
        copy=False,
        groups="base.group_erp_manager",
    )
    mh_payfacto_pending_ref = fields.Char(
        string="PayFacto / 360 Pending Terminal Reference",
        copy=False,
        help="Stable reference of a terminal charge/refund that was sent but "
             "whose result Odoo has not yet confirmed. While this is set, the "
             "charge wizard recovers the result with a status check instead of "
             "sending a second transaction, so a dropped or retried request "
             "cannot charge the card twice. Cleared automatically once the "
             "charge is recorded or the terminal reports a final decline.",
    )
    mh_payfacto_pending_ref_at = fields.Char(
        string="PayFacto / 360 Pending Reference Timestamp",
        copy=False,
        help="ISO timestamp the pending terminal reference was sent at, so a "
             "later recovery status check queries the correct transaction date "
             "even across a day boundary.",
    )

    def write(self, vals):
        # Once a record is marked charged/refunded the terminal transaction has
        # resolved, so drop any pending-recovery reference in the SAME write
        # (and therefore the same commit) that records the success. An explicit
        # pending-ref value in the same write always wins.
        if (
            vals.get("mh_payfacto_charge_state") in ("charged", "refunded")
            and "mh_payfacto_pending_ref" not in vals
        ):
            vals = dict(vals)
            vals["mh_payfacto_pending_ref"] = False
            vals.setdefault("mh_payfacto_pending_ref_at", False)
        return super().write(vals)

    def action_mh_payfacto_open_charge_wizard(self):
        self.ensure_one()
        posting_option = (
            "counter_sale"
            if self.currency_id.compare_amounts(self.amount_total, 0.0) < 0
            else "pay_process"
        )
        return {
            "type": "ir.actions.act_window",
            "name": "Charge Terminal",
            "res_model": "mh.payfacto.charge.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "active_model": self._name,
                "active_id": self.id,
                "default_sale_order_id": self.id,
                "default_partner_id": self.partner_id.commercial_partner_id.id,
                "default_currency_id": self.currency_id.id,
                "default_amount": self.amount_total,
                "default_posting_option": posting_option,
            },
        }
