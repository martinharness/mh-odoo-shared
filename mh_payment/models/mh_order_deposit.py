"""Sales-order deposits as outstanding customer credits.

Instead of recording a customer deposit as a separate down-payment *invoice*
(which the final invoice then deducts with a confusing net-of-tax line), a
deposit is a plain customer payment tagged to the order. It sits as an
outstanding credit and is applied to the order's invoice(s) when they post, so
the final invoice keeps its real Subtotal / Tax / Total and shows the deposit in
the "Current Payments Applied to Invoice" section - exactly like a card payment.
"""

from odoo import _, api, fields, models


class AccountPayment(models.Model):
    _inherit = "account.payment"

    amh_sale_order_id = fields.Many2one(
        "sale.order",
        string="Deposit for Sales Order",
        index=True,
        copy=False,
        help="Set when this customer payment is a deposit taken against a sales "
        "order. It is applied to the order's invoice(s) when they are posted, "
        "instead of creating a separate down-payment invoice.",
    )


class SaleOrder(models.Model):
    _inherit = "sale.order"

    amh_deposit_payment_ids = fields.One2many(
        "account.payment",
        "amh_sale_order_id",
        string="Deposits",
    )
    amh_deposit_count = fields.Integer(
        string="Deposit Count",
        compute="_compute_amh_deposit_totals",
    )
    amh_deposit_total = fields.Monetary(
        string="Deposits Received",
        currency_field="currency_id",
        compute="_compute_amh_deposit_totals",
        help="Total customer deposits recorded against this order.",
    )

    @api.depends("amh_deposit_payment_ids.amount", "amh_deposit_payment_ids.state")
    def _compute_amh_deposit_totals(self):
        for order in self:
            deposits = order.amh_deposit_payment_ids.filtered(
                lambda p: p.state not in ("draft", "canceled", "cancel", "rejected")
            )
            order.amh_deposit_count = len(deposits)
            order.amh_deposit_total = sum(deposits.mapped("amount"))

    def action_amh_view_deposits(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Deposits"),
            "res_model": "account.payment",
            "domain": [("amh_sale_order_id", "=", self.id)],
            "view_mode": "list,form",
            "context": {"create": False},
        }


class AccountMove(models.Model):
    _inherit = "account.move"

    def _post(self, soft=True):
        posted = super()._post(soft=soft)
        posted._amh_apply_order_deposits()
        return posted

    def _amh_apply_order_deposits(self):
        """Apply an order's outstanding customer deposits to its posted invoice.

        Uses Odoo's own outstanding-credits widget to decide which lines are
        assignable, then assigns only the ones that belong to this order's
        deposit payments, up to the invoice residual. Never blocks posting: a
        deposit that cannot be auto-applied (partner/account edge cases) can
        still be added from the invoice's outstanding-credits panel by hand.
        """
        AccountMoveLine = self.env["account.move.line"]
        for move in self:
            if move.move_type != "out_invoice" or move.state != "posted":
                continue
            if move.currency_id.is_zero(move.amount_residual):
                continue
            if "sale_line_ids" not in AccountMoveLine._fields:
                continue

            orders = move.invoice_line_ids.sale_line_ids.order_id
            deposits = orders.amh_deposit_payment_ids if orders else self.env["account.payment"]
            deposit_move_ids = set(deposits.mapped("move_id").ids)
            if not deposit_move_ids:
                continue

            if "invoice_outstanding_credits_debits_widget" not in move._fields:
                continue
            widget = move.invoice_outstanding_credits_debits_widget or {}
            content = widget.get("content") or [] if isinstance(widget, dict) else []

            for item in content:
                if move.currency_id.is_zero(move.amount_residual):
                    break
                line_id = item.get("id")
                if not line_id:
                    continue
                line = AccountMoveLine.browse(line_id)
                if line.exists() and line.move_id.id in deposit_move_ids:
                    try:
                        move.js_assign_outstanding_line(line_id)
                    except Exception:  # noqa: BLE001 - never break posting over a deposit
                        continue
        return True
