"""Credit Card terms: no invoice is confirmed until the card is charged.

A customer on Credit Card terms is never meant to carry an open balance - the
card on file is charged when the order ships. If someone validates the delivery,
creates the invoice and clicks Confirm instead of using Charge Velox Card, the
invoice posts unpaid and sits on the account until the monthly statements turn
it up. This is the guard against that.

Where it sits, and why there
----------------------------
The card is charged at one of several points (Pay & Process from the order or
delivery, Pay Invoice from the invoice, the PayFacto terminal, Counter Sale),
but every one of them goes through the same step first: the invoice is
confirmed (``action_post``) and *then* the card is charged. So the one place all
the paths meet is ``action_post``, and the guard lives there:

* Confirming a customer invoice whose payment term has **Charge Card Before
  Invoicing** ticked is refused, unless the money is already in hand.
* "In hand" means: the charge flows themselves (they set the context key
  below, because they charge the card immediately after posting), or the
  invoice / its orders already have a done or authorized online transaction,
  or unapplied deposits on its orders cover the total.

Only the user-level ``action_post`` is guarded - not ``_post`` - so scheduled
and system postings are never broken by it.

Customer paying another way (cheque, e-Transfer)? Change the invoice's payment
term, then confirm. That leaves a trail and is a deliberate act.
"""

from odoo import _, models
from odoo.exceptions import UserError
from odoo.tools.misc import formatLang

# Set by flows that charge / collect payment right after posting the invoice.
CARD_TERMS_BYPASS_KEY = "mh_card_terms_payment_now"


class AccountMove(models.Model):
    _inherit = "account.move"

    def action_post(self):
        if not self.env.context.get(CARD_TERMS_BYPASS_KEY):
            self._mh_check_card_terms_charged()
        return super().action_post()

    # ------------------------------------------------------------------
    def _mh_card_terms_applies(self):
        self.ensure_one()
        return (
            self.move_type == "out_invoice"
            and self.state == "draft"
            and bool(self.invoice_payment_term_id)
            and bool(self.invoice_payment_term_id.mh_card_charge_required)
        )

    def _mh_card_terms_covered_amount(self):
        """Money already in hand for this draft invoice, in invoice currency."""
        self.ensure_one()
        orders = self.invoice_line_ids.sale_line_ids.order_id
        covered = 0.0

        txs = self.env["payment.transaction"]
        if "transaction_ids" in self._fields:
            txs |= self.sudo().transaction_ids
        if orders and "transaction_ids" in orders._fields:
            txs |= orders.sudo().transaction_ids
        for tx in txs.filtered(lambda t: t.state in ("done", "authorized")):
            if tx.currency_id == self.currency_id:
                covered += tx.amount

        if orders and "amh_deposit_payment_ids" in orders._fields:
            deposits = orders.sudo().amh_deposit_payment_ids.filtered(
                lambda p: p.state not in ("draft", "canceled", "cancel", "rejected")
            )
            for line in deposits.move_id.line_ids:
                if line.account_id.account_type == "asset_receivable" and not line.reconciled:
                    covered += -(line.amount_residual_currency if line.currency_id == self.currency_id else line.amount_residual)

        return covered

    def _mh_card_terms_uncharged(self):
        return self.filtered(
            lambda move: move._mh_card_terms_applies()
            and move.currency_id.compare_amounts(
                move.amount_total - move._mh_card_terms_covered_amount(), 0.0
            ) > 0
        )

    def _mh_check_card_terms_charged(self):
        blocked = self._mh_card_terms_uncharged()
        if not blocked:
            return

        term_names = ", ".join(sorted(set(blocked.mapped("invoice_payment_term_id.name"))))
        lines = "\n".join(
            "- %s  (%s, %s)" % (
                move.partner_id.display_name,
                move.invoice_origin or move.ref or _("no order"),
                formatLang(self.env, move.amount_total, currency_obj=move.currency_id),
            )
            for move in blocked
        )
        message = _(
            "This invoice is on %(terms)s terms, so it can't be confirmed until the card is charged:\n"
            "%(lines)s\n\n"
            "Use the Charge / Refund Velox Card button - it confirms the invoice and charges "
            "the card in one step (Pay Invoice here, or Pay & Process from the order or delivery). "
            "For a counter sale, use Counter Sale.\n\n"
            "If this customer is paying another way (cheque, e-Transfer), change the "
            "invoice's Payment Terms first, then confirm.",
            terms=term_names,
            lines=lines,
        )

        raise UserError(message)
