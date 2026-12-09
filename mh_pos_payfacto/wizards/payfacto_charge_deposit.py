"""Backend terminal "Down Payment" records a customer deposit, not a DP invoice.

The "Down Payment" button on the Charge Terminal wizard used to build a 100%
down-payment invoice (``sale.advance.payment.inv``) and register the terminal
charge against it. AMH now records deposits as a customer payment - an
outstanding credit tagged to the sales order - the same treatment as the
"Record Deposit" button, so the final invoice keeps its real Subtotal / Tax /
Total and simply shows the deposit in its payments section. This layer replaces
the down-payment path with that deposit flow while keeping the real terminal
charge and the AMEX / card-brand account routing and card-used capture the
routing layer already provides.

It also auto-confirms a quotation before a Counter Sale: Pay & Deliver, so the
button works straight from a Quotation / Quotation Sent order (which has no
delivery to force-validate until it is confirmed).

Imported after ``payfacto_charge_payment_routing`` in ``wizards/__init__.py``;
method resolution does not depend on the order, but this keeps the deposit
layer visibly last.
"""

import logging
from uuid import uuid4

from odoo import _, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class PayFactoChargeWizardDeposit(models.TransientModel):
    _inherit = "mh.payfacto.charge.wizard"

    # ------------------------------------------------------------------
    # Counter Sale straight from a quotation
    # ------------------------------------------------------------------
    def _action_counter_sale_pay_deliver(self):
        """Confirm a draft/sent quotation first so there is a delivery to force.

        A quotation has no outgoing picking until it is confirmed, so Counter
        Sale used to fail with "No open outgoing delivery was found". Confirming
        it here lets the cashier ring a walk-in sale straight off the quotation.
        """
        order = self.sale_order_id
        if order and order.state in ("draft", "sent"):
            order.sudo().action_confirm()
        return super()._action_counter_sale_pay_deliver()

    # ------------------------------------------------------------------
    # Down Payment -> customer deposit (no down-payment invoice)
    # ------------------------------------------------------------------
    def _action_charge_with_option(self, posting_option):
        if posting_option == "down_payment":
            return self._mh_charge_and_record_deposit()
        return super()._action_charge_with_option(posting_option)

    def _mh_charge_and_record_deposit(self):
        self.ensure_one()
        self.posting_option = "down_payment"
        self._ensure_guard_rail_state()

        order = self.sale_order_id
        if not order:
            raise ValidationError(_("A sale order is required to record a deposit."))

        # 1. Charge the terminal (real money) before touching Accounting, so a
        #    declined card never confirms the order or records a deposit.
        try:
            payload, response = self._charge_terminal()
        except Exception as error:
            self._mark_charge_failed(str(error))
            raise

        if not self._is_approved(response):
            message = self._error_message(response)
            self._mark_charge_failed(message, response)
            raise UserError(_("PayFacto / 360 terminal charge failed: %s") % message)

        approved_amount = self._approved_amount(response)
        if self.currency_id.compare_amounts(approved_amount, self.amount):
            self.amount = approved_amount

        transaction_id = self._extract_transaction_id(response, payload)
        auth_code = self._extract_auth_code(response)

        # 2. Card approved: confirm the quotation, record the deposit.
        try:
            if order.state in ("draft", "sent"):
                order.sudo().action_confirm()
            if order.state != "sale":
                raise UserError(_("The order could not be confirmed."))
            self._mh_create_terminal_deposit(response, transaction_id)
        except Exception as error:
            order.message_post(body=_(
                "PayFacto / 360 terminal deposit was APPROVED on the card, but Odoo could "
                "not record the deposit automatically. Record a customer payment for "
                "%(amount).2f %(currency)s against this order by hand.<br/>"
                "Transaction ID: %(transaction)s<br/>Auth code: %(auth)s<br/>Error: %(error)s",
                amount=self.amount,
                currency=self.currency_id.name,
                transaction=transaction_id or "",
                auth=auth_code or "",
                error=error,
            ))
            raise

        order.message_post(body=_(
            "PayFacto / 360 terminal deposit recorded as a customer credit on this order.<br/>"
            "Amount: %(amount).2f %(currency)s<br/>"
            "Transaction ID: %(transaction)s<br/>Auth code: %(auth)s",
            amount=self.amount,
            currency=self.currency_id.name,
            transaction=transaction_id or "",
            auth=auth_code or "",
        ))
        return self._return_to_record(order)

    def _mh_create_terminal_deposit(self, response, transaction_id):
        """Create a posted customer deposit tagged to the order.

        Routes to the terminal's landing line (AMEX to its own account when
        configured) and stamps the card used, reusing the routing layer's
        helpers so the deposit matches a full terminal charge. Applies to any
        already-posted invoice immediately, like the Record Deposit wizard.
        """
        self.ensure_one()
        order = self.sale_order_id
        Payment = self.env["account.payment"]

        card_type = (response or {}).get("CardType") or ""
        try:
            line = self._mh_payment_method_line(card_type=card_type)
        except Exception:  # noqa: BLE001 - routing is best-effort, never blocks
            _logger.exception("mh_pos_payfacto: could not resolve a deposit method line")
            line = self.env["account.payment.method.line"]
        try:
            card_display = self._mh_payfacto_card_display(response)
        except Exception:  # noqa: BLE001 - display only
            card_display = ""

        vals = {
            "payment_type": "inbound",
            "partner_type": "customer",
            "partner_id": (order.partner_invoice_id or order.partner_id).id,
            "amount": self.amount,
            "date": fields.Date.context_today(self),
            "journal_id": self.journal_id.id,
            "memo": order.name,
        }
        # amh_sale_order_id / amh_card_display are defined by mh_payment /
        # mh_pos_payfacto respectively; guard the writes so a charge that has
        # already been approved is never broken by a missing field.
        if "amh_sale_order_id" in Payment._fields:
            vals["amh_sale_order_id"] = order.id
        if line:
            vals["payment_method_line_id"] = line.id
        if card_display and "amh_card_display" in Payment._fields:
            vals["amh_card_display"] = card_display

        payment = Payment.create(vals)
        payment.action_post()

        invoices = order.invoice_ids.filtered(
            lambda move: move.move_type == "out_invoice" and move.state == "posted"
        )
        if invoices and hasattr(invoices, "_amh_apply_order_deposits"):
            invoices._amh_apply_order_deposits()
        return payment
