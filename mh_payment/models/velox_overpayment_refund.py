"""Refund a Velox card overpayment back to the card it came from.

When an order shrinks after the card was charged, the extra money sits on the
customer's account as an unapplied credit on the card payment. The Charge /
Refund Velox Card wizard only refunds through a credit note, which is right for
returns but wrong here: nothing was returned, so no sales or HST should be
reversed.

This plugs Velox into Odoo's own payment refund flow instead:

* ``payment.transaction._send_refund_request`` sends ``type=refund`` to Velox
  against the original gateway transaction (the one the payment came from).
* The outbound payment is posted with the "Outgoing Credit Card (Velox)"
  method and memo "Velox refund <id>", like the refunds keyed by hand.
* That outbound payment is reconciled straight against the open credit left on
  the original payment, so the customer's balance ends at zero.

``payment.refund.wizard`` defaults to, and is capped at, the part of the payment
that is NOT applied to an invoice. Refunding money that paid for goods is a
return and still goes through the credit-note flow.

Entry points: the standard Refund button on the card payment, plus a
"Refund Overpayment" button on the invoice and the sales order whenever one of
their Velox card payments has money left over.
"""

import logging

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools import float_compare, float_is_zero

_logger = logging.getLogger(__name__)


class PaymentTransactionVeloxRefund(models.Model):
    _inherit = "payment.transaction"

    def _send_refund_request(self):
        """Send the refund to Velox (``self`` is the refund transaction)."""
        if self.provider_code != "velox":
            return super()._send_refund_request()

        source = self.source_transaction_id
        if not source or not source.provider_reference:
            raise ValidationError(_(
                "Odoo can't find the original Velox transaction for this payment, "
                "so nothing was refunded."
            ))

        provider = self.provider_id
        # A UserError here (neutralized database, gateway unreachable) is not
        # caught by payment.transaction._refund, so the whole refund rolls back
        # and nothing is left half-done.
        response = provider._velox_refund_transaction(
            source.provider_reference,
            abs(self.amount),
            order_reference=self.reference,
        )
        if not provider._velox_is_approved(response):
            # Caught by _refund: the refund transaction is set in error and the
            # user gets the message. No payment is created.
            raise ValidationError(_(
                "Velox did not approve the refund: %s",
                provider._velox_get_error_message(response),
            ))

        response.update({
            "reference": self.reference,
            # Positive, like every provider reports a refund: Odoo's
            # _validate_amount negates it to match the negative refund tx.
            "amount": abs(self.amount),
            "currency_code": self.currency_id.name,
        })
        self._process("velox", response)
        # Post the refund payment now rather than waiting for the post-processing
        # cron, so it is on the customer's account when the wizard closes.
        if self.state == "done" and not self.is_post_processed:
            self._post_process()

    def _create_payment(self, **extra_create_values):
        is_velox_refund = self.provider_code == "velox" and self.operation == "refund"
        if is_velox_refund:
            method_line = self._mh_velox_refund_method_line()
            if method_line:
                extra_create_values.setdefault("payment_method_line_id", method_line.id)
            extra_create_values.setdefault(
                "memo", _("Velox refund %s", self.provider_reference or self.reference)
            )
        payment = super()._create_payment(**extra_create_values)
        if is_velox_refund:
            self._mh_velox_reconcile_refund(payment)
        return payment

    def _mh_velox_refund_method_line(self):
        """The outbound card method line sharing the Velox inbound line's account."""
        self.ensure_one()
        journal = self.provider_id.journal_id
        inbound = journal.inbound_payment_method_line_ids.filtered(
            lambda line: line.payment_provider_id == self.provider_id
        )[:1]
        if not inbound:
            return self.env["account.payment.method.line"]
        candidates = journal.outbound_payment_method_line_ids.filtered(
            lambda line: line.payment_account_id == inbound.payment_account_id
        )
        velox = candidates.filtered(lambda line: "velox" in (line.name or "").lower())
        return (velox or candidates)[:1]

    def _mh_velox_reconcile_refund(self, refund_payment):
        """Match the refund against the credit left open on the original payment."""
        self.ensure_one()
        source_payment = self.source_transaction_id.payment_id
        if not refund_payment or not refund_payment.move_id or not source_payment.move_id:
            return
        account = refund_payment.destination_account_id
        partner = refund_payment.partner_id.commercial_partner_id
        lines = (refund_payment.move_id.line_ids + source_payment.move_id.line_ids).filtered(
            lambda line: line.account_id == account
            and not line.reconciled
            and line.partner_id.commercial_partner_id == partner
        )
        if not (lines.filtered(lambda l: l.balance > 0) and lines.filtered(lambda l: l.balance < 0)):
            return
        try:
            with self.env.cr.savepoint():
                lines.reconcile()
        except Exception:  # noqa: BLE001 - the refund itself already went through
            _logger.exception(
                "Velox refund %s: could not reconcile payment %s with %s",
                self.reference, refund_payment.name, source_payment.name,
            )


class AccountPaymentVeloxOverpayment(models.Model):
    _inherit = "account.payment"

    def _mh_unapplied_amount(self):
        """Money on this customer payment not yet applied to any invoice."""
        self.ensure_one()
        if self.state in ("draft", "canceled") or not self.move_id:
            return 0.0
        lines = self.move_id.line_ids.filtered(
            lambda line: line.account_id == self.destination_account_id
        )
        # A customer receipt leaves a credit (negative residual) while unapplied.
        return max(-sum(lines.mapped("amount_residual_currency")), 0.0)

    def _mh_is_velox_card_payment(self):
        self.ensure_one()
        tx = self.sudo().payment_transaction_id
        return bool(
            tx
            and tx.provider_code == "velox"
            and tx.operation != "refund"
            and self.payment_type == "inbound"
        )

    def _mh_linked_orders(self):
        self.ensure_one()
        orders = self.sudo().payment_transaction_id.sale_order_ids
        if "amh_sale_order_id" in self._fields:
            orders |= self.sudo().amh_sale_order_id
        return orders

    def _mh_orders_settled(self):
        """True when nothing more will be invoiced against this payment's orders.

        A deposit taken before invoicing (or ahead of a back-order) is unapplied
        on purpose; it only becomes an overpayment once its orders are fully
        invoiced, or cancelled.
        """
        self.ensure_one()
        for order in self._mh_linked_orders():
            if order.state == "cancel":
                continue
            if order.state != "sale" or order.invoice_status != "invoiced":
                return False
            if order.invoice_ids.filtered(lambda inv: inv.state == "draft"):
                return False
        return True

    def _mh_velox_overpaid(self):
        """The Velox card payments in ``self`` with money left over to refund."""
        return self.filtered(
            lambda p: p._mh_is_velox_card_payment()
            and not float_is_zero(p._mh_unapplied_amount(), precision_rounding=p.currency_id.rounding)
            and p.amount_available_for_refund > 0
            and p._mh_orders_settled()
        )

    def action_mh_refund_overpayment(self):
        self.ensure_one()
        return {
            "name": _("Refund Overpayment"),
            "type": "ir.actions.act_window",
            "view_mode": "form",
            "res_model": "payment.refund.wizard",
            "target": "new",
            "context": {"active_id": self.id, "active_model": "account.payment"},
        }


class PaymentRefundWizardVeloxOverpayment(models.TransientModel):
    _inherit = "payment.refund.wizard"

    mh_is_velox = fields.Boolean(compute="_compute_mh_unapplied_amount")
    mh_unapplied_amount = fields.Monetary(
        string="Not Applied to Invoices",
        compute="_compute_mh_unapplied_amount",
        help="The part of this card payment that is sitting on the customer's "
        "account as a credit. Only this much can be refunded here; refunding money "
        "that paid for goods is a return and goes through a credit note.",
    )

    @api.depends("payment_id")
    def _compute_mh_unapplied_amount(self):
        for wizard in self:
            payment = wizard.payment_id
            is_velox = bool(payment) and payment._mh_is_velox_card_payment()
            wizard.mh_is_velox = is_velox
            wizard.mh_unapplied_amount = payment._mh_unapplied_amount() if is_velox else 0.0

    @api.depends("amount_available_for_refund", "payment_id")
    def _compute_amount_to_refund(self):
        super()._compute_amount_to_refund()
        for wizard in self:
            if wizard.mh_is_velox:
                wizard.amount_to_refund = min(
                    wizard.amount_available_for_refund, wizard.mh_unapplied_amount
                )

    @api.constrains("amount_to_refund")
    def _check_mh_velox_unapplied(self):
        for wizard in self:
            if not wizard.mh_is_velox:
                continue
            rounding = wizard.currency_id.rounding or 0.01
            if float_compare(
                wizard.amount_to_refund, wizard.mh_unapplied_amount, precision_rounding=rounding
            ) > 0:
                raise ValidationError(_(
                    "Only %(amount)s of this card payment is not applied to an invoice, "
                    "so that is the most that can be refunded here. To refund money "
                    "that paid for goods, make a credit note and use Charge / Refund "
                    "Velox Card on it.",
                    amount=wizard.currency_id.format(wizard.mh_unapplied_amount),
                ))


class AccountMoveVeloxOverpayment(models.Model):
    _inherit = "account.move"

    mh_overpaid_velox_payment_id = fields.Many2one(
        "account.payment", compute="_compute_mh_overpaid_velox_payment"
    )
    mh_overpaid_velox_amount = fields.Monetary(
        string="Card Overpayment", compute="_compute_mh_overpaid_velox_payment"
    )

    def _compute_mh_overpaid_velox_payment(self):
        Payment = self.env["account.payment"]
        for move in self:
            payment = Payment
            if move.move_type == "out_invoice" and move.state == "posted":
                payments = move.sudo().transaction_ids.payment_id
                for line in move.line_ids.filtered(
                    lambda l: l.account_id.account_type == "asset_receivable"
                ):
                    counterparts = (
                        line.matched_credit_ids.credit_move_id
                        + line.matched_debit_ids.debit_move_id
                    )
                    payments |= counterparts.move_id.origin_payment_id
                payment = payments._mh_velox_overpaid()[:1]
            move.mh_overpaid_velox_payment_id = payment
            move.mh_overpaid_velox_amount = payment._mh_unapplied_amount() if payment else 0.0

    def action_mh_refund_overpayment(self):
        self.ensure_one()
        if not self.mh_overpaid_velox_payment_id:
            raise ValidationError(_("There is no card overpayment on this invoice."))
        return self.mh_overpaid_velox_payment_id.action_mh_refund_overpayment()


class SaleOrderVeloxOverpayment(models.Model):
    _inherit = "sale.order"

    mh_overpaid_velox_payment_id = fields.Many2one(
        "account.payment", compute="_compute_mh_overpaid_velox_payment"
    )
    mh_overpaid_velox_amount = fields.Monetary(
        string="Card Overpayment", compute="_compute_mh_overpaid_velox_payment"
    )

    def _compute_mh_overpaid_velox_payment(self):
        Payment = self.env["account.payment"]
        for order in self:
            payments = Payment
            if order.id:  # skip unsaved orders
                payments = order.sudo().transaction_ids.payment_id
                if "amh_sale_order_id" in Payment._fields:
                    payments |= Payment.sudo().search([("amh_sale_order_id", "=", order.id)])
            payment = payments._mh_velox_overpaid()[:1]
            order.mh_overpaid_velox_payment_id = payment
            order.mh_overpaid_velox_amount = payment._mh_unapplied_amount() if payment else 0.0

    def action_mh_refund_overpayment(self):
        self.ensure_one()
        if not self.mh_overpaid_velox_payment_id:
            raise ValidationError(_("There is no card overpayment on this order."))
        return self.mh_overpaid_velox_payment_id.action_mh_refund_overpayment()
