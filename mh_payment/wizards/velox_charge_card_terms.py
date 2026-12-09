"""Charge Velox Card: Credit Card terms bypass, card on the payment, deposits.

1. The charge wizard confirms the invoice and then charges the card straight
   away, so its posting carries ``mh_card_terms_payment_now`` and the Credit Card
   terms guard (models/account_move_card_terms_guard.py) lets it through.

2. The Odoo payment it registers had no record of the card - the payment read
   "Velox" with a memo of "Velox <transaction id>", which means nothing to a
   customer. The card summary ("Visa •••• 1111 · exp 04/28") is now passed
   through the context key ``mh_payfacto_card_display``; mh_pos_payfacto's
   account.payment.create stores it on ``amh_card_display`` exactly as it does
   for a terminal charge, so the payment form, invoice and payment receipt all
   show the card. A plain context key keeps mh_payment free of a hard
   dependency on mh_pos_payfacto.

3. Opened from a sales order that already has a deposit (a customer payment
   tagged to the order, not yet applied to an invoice), the amount defaulted to
   the full order total. The old workaround - post the invoice first so the
   deposit applies - is now blocked by the guard on Credit Card terms. The
   default now subtracts the order's unapplied deposits, so Pay & Process
   charges just the balance; the deposit is applied when the invoice posts.

Imported last in ``wizards/__init__.py`` so it wraps every other layer.
"""

import logging

from odoo import api, models

from odoo.addons.mh_payment.models.account_move_card_terms_guard import CARD_TERMS_BYPASS_KEY

_logger = logging.getLogger(__name__)

CARD_DISPLAY_CONTEXT_KEY = "mh_payfacto_card_display"


class VeloxChargeWizardCardTerms(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    def _mh_card_summary(self):
        self.ensure_one()
        if not self.token_id:
            return ""
        try:
            return self.token_id.sudo()._mh_velox_card_summary() or ""
        except Exception:  # noqa: BLE001 - display only, never block a charge
            _logger.exception("mh_payment: could not build the Velox card summary")
            return ""

    @api.model
    def _mh_order_unapplied_deposits(self, sale_order):
        """Deposits on the order still sitting as an open credit, in order currency."""
        order = sale_order.sudo()
        if not order or "amh_deposit_payment_ids" not in order._fields:
            return 0.0
        deposits = order.amh_deposit_payment_ids.filtered(
            lambda p: p.state not in ("draft", "canceled", "cancel", "rejected")
        )
        total = 0.0
        for line in deposits.move_id.line_ids:
            if line.account_id.account_type == "asset_receivable" and not line.reconciled:
                if line.currency_id == order.currency_id:
                    total -= line.amount_residual_currency
                else:
                    total -= line.amount_residual
        return max(total, 0.0)

    @api.model
    def _get_sale_order_balance_amount(self, sale_order):
        balance = super()._get_sale_order_balance_amount(sale_order)
        order = sale_order.sudo()
        open_invoices = order.invoice_ids.filtered(
            lambda move: move.state == "posted"
            and move.move_type in ("out_invoice", "out_receipt")
            and move.payment_state not in ("paid", "in_payment", "reversed")
            and move.amount_residual > 0
        )
        if open_invoices:
            # Already invoiced: the base returned the invoices' residual, which
            # has the deposits applied to it.
            return balance
        balance -= self._mh_order_unapplied_deposits(order)
        if order.currency_id.compare_amounts(balance, 0.0) <= 0:
            return 0.0
        return order.currency_id.round(balance)

    def _post_invoices(self, invoices):
        return super()._post_invoices(
            invoices.with_context(**{CARD_TERMS_BYPASS_KEY: True})
        )

    def _register_invoice_payment(self, invoices, transaction_id):
        wizard = self
        summary = self._mh_card_summary()
        if summary and not self.env.context.get(CARD_DISPLAY_CONTEXT_KEY):
            wizard = self.with_context(**{CARD_DISPLAY_CONTEXT_KEY: summary})
        return super(VeloxChargeWizardCardTerms, wizard)._register_invoice_payment(
            invoices, transaction_id
        )

    def _mh_create_velox_deposit(self, transaction_id):
        # The deposit layer stamps the picker label, which can carry
        # " — expires soon"; the customer-facing payment wants the plain card.
        payment = super()._mh_create_velox_deposit(transaction_id)
        summary = self._mh_card_summary()
        if summary and payment and "amh_card_display" in payment._fields:
            payment.amh_card_display = summary
        return payment
