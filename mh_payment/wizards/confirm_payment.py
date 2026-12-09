from odoo import _, api, fields, models
from odoo.exceptions import UserError


class MhSaleConfirmPayment(models.TransientModel):
    _name = "mh.sale.confirm.payment"
    _description = "Record Deposit on a Quotation or Sales Order"

    def _resolve_method_line(self):
        """Best default inbound payment method line for the order's payment kind.

        e-Transfer orders default to the e-Transfer line (CAD Chequing), PayPal
        orders to the PayPal line (PayPal journal), so the money lands where it
        can be reconciled - PayPal fees included - later. The user can override.
        """
        order_id = self.env.context.get("default_sale_order_id")
        order = self.env["sale.order"].browse(order_id) if order_id else self.env["sale.order"]
        company = (order.company_id if order else False) or self.env.company
        PML = self.env["account.payment.method.line"]
        base = [
            ("payment_type", "=", "inbound"),
            ("journal_id.company_id", "=", company.id),
        ]
        kind = order.mh_quote_pay_kind if order else False
        line = PML.browse()
        if kind == "paypal":
            line = PML.search(base + [("name", "ilike", "paypal")], limit=1)
        elif kind == "etransfer":
            line = PML.search(base + [("name", "ilike", "e-transfer")], limit=1)
        if not line:
            line = PML.search(base + [("journal_id.type", "=", "bank")], limit=1)
        if not line:
            line = PML.search(base, limit=1)
        return line

    def _default_payment_method_line_id(self):
        return self._resolve_method_line()

    def _default_journal_id(self):
        return self._resolve_method_line().journal_id

    def _default_communication(self):
        order = self._context_order()
        return order.name if order else False

    def _default_amount(self):
        """Default to the balance still owing on the order.

        For a first deposit that is the full order total; for a follow-up
        deposit on an order that already has one, it is what is left after the
        deposits already recorded - so "add a $50 item, Record Deposit"
        defaults to $50. The user can always lower it for a partial payment.
        """
        order = self._context_order()
        if not order:
            return 0.0
        deposits = order.amh_deposit_total if "amh_deposit_total" in order._fields else 0.0
        outstanding = (order.amount_total or 0.0) - (deposits or 0.0)
        return outstanding if outstanding > 0 else 0.0

    def _context_order(self):
        order_id = self.env.context.get("default_sale_order_id")
        if order_id:
            order = self.env["sale.order"].browse(order_id)
            if order.exists():
                return order
        return self.env["sale.order"]

    sale_order_id = fields.Many2one(
        "sale.order",
        string="Quotation",
        required=True,
        ondelete="cascade",
    )
    company_id = fields.Many2one(
        related="sale_order_id.company_id",
        string="Company",
    )
    currency_id = fields.Many2one(
        related="sale_order_id.currency_id",
        string="Currency",
    )
    amount_total = fields.Monetary(
        related="sale_order_id.amount_total",
        string="Order Total",
    )
    amount = fields.Monetary(
        string="Amount to Record",
        currency_field="currency_id",
        required=True,
        default=_default_amount,
        help="Amount the customer paid. Defaults to the balance still owing on "
        "the order; lower it to record a partial deposit.",
    )
    journal_id = fields.Many2one(
        "account.journal",
        string="Payment Journal",
        required=True,
        domain="[('type', 'in', ('bank', 'cash'))]",
        default=_default_journal_id,
    )
    payment_method_line_id = fields.Many2one(
        "account.payment.method.line",
        string="Payment Method",
        required=True,
        domain="[('payment_type', '=', 'inbound'), ('journal_id', '=', journal_id)]",
        default=_default_payment_method_line_id,
    )
    payment_date = fields.Date(
        string="Payment Date",
        required=True,
        default=fields.Date.context_today,
    )
    communication = fields.Char(string="Memo", default=_default_communication)

    @api.onchange("journal_id")
    def _onchange_journal_id(self):
        """Keep the payment method aligned with the chosen journal.

        Prefer the line that matches the order's payment kind (e-Transfer /
        PayPal) so it is not clobbered by the generic first line when the form
        triggers this onchange for the defaulted journal.
        """
        if not self.journal_id:
            self.payment_method_line_id = False
            return
        lines = self.journal_id.inbound_payment_method_line_ids
        kind = self.sale_order_id.mh_quote_pay_kind
        preferred = lines.browse()
        if kind == "paypal":
            preferred = lines.filtered(lambda l: "paypal" in (l.name or "").lower())
        elif kind == "etransfer":
            preferred = lines.filtered(lambda l: "e-transfer" in (l.name or "").lower())
        self.payment_method_line_id = (preferred[:1] or lines[:1]).id

    def action_confirm_and_pay(self):
        """Record the payment as a deposit tagged to the order.

        Works on both a quotation and a confirmed sales order:

        * on a quotation it confirms the order first, then records the deposit;
        * on a sales order it simply records the deposit (an initial or a
          follow-up one).

        The deposit is a customer payment (an outstanding credit) tagged to the
        order - NOT a down-payment invoice. The order is left open so the final
        invoice is still cut on delivered quantities, and the deposit is applied
        to that invoice automatically when it posts. The final invoice then
        shows its real totals with the deposit in the payments section. If the
        order already has a posted invoice, the deposit is applied right away.
        """
        self.ensure_one()
        order = self.sale_order_id

        # 1. Confirm the quotation into a sales order (no-op if already a sale).
        if order.state in ("draft", "sent"):
            order.action_confirm()
        if order.state != "sale":
            raise UserError(
                _("The order could not be confirmed, so the payment was not recorded.")
            )

        if self.amount <= 0.0:
            raise UserError(_("Enter a deposit amount greater than zero."))

        # 2. Record the deposit as a customer payment (outstanding credit),
        #    tagged to the order. No down-payment invoice is created.
        payment_vals = {
            "payment_type": "inbound",
            "partner_type": "customer",
            "partner_id": (order.partner_invoice_id or order.partner_id).id,
            "amount": self.amount,
            "date": self.payment_date,
            "journal_id": self.journal_id.id,
            "memo": self.communication or order.name,
            "amh_sale_order_id": order.id,
        }
        if self.payment_method_line_id:
            payment_vals["payment_method_line_id"] = self.payment_method_line_id.id
        payment = self.env["account.payment"].create(payment_vals)
        payment.action_post()

        # 3. If this order already has a posted invoice, apply the deposit to it
        #    right away (a follow-up deposit taken after invoicing).
        invoices = order.invoice_ids.filtered(
            lambda move: move.move_type == "out_invoice" and move.state == "posted"
        )
        if invoices:
            invoices._amh_apply_order_deposits()

        # 4. Open the sales order, where the deposit now shows.
        return {
            "type": "ir.actions.act_window",
            "name": _("Sales Order"),
            "res_model": "sale.order",
            "res_id": order.id,
            "view_mode": "form",
            "target": "current",
        }
