"""Backend "Charge Velox Card" > Down Payment records a customer deposit.

The Down Payment button on the Charge Velox Card wizard used to build a 100%
down-payment invoice (``sale.advance.payment.inv``) and register the card
charge against it. AMH now records deposits as a customer payment - an
outstanding credit tagged to the sales order - the same treatment as the
"Record Deposit" button, so the final invoice keeps its real Subtotal / Tax /
Total and simply shows the deposit in its payments section. This layer replaces
the down-payment path with that deposit flow while keeping the real Velox
charge and the brand-aware landing-account routing (AMEX to its own account).

The card used is stamped on the payment via ``amh_card_display`` when the field
is present (it is defined by mh_pos_payfacto); this keeps mh_payment free of a
hard dependency on that module.

Imported last in ``wizards/__init__.py``.
"""

import logging
from uuid import uuid4

from odoo import _, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class VeloxChargeWizardDeposit(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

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

        # 1. Charge the vaulted card (real money) before touching Accounting.
        order_reference = "ODOO-VELOX-DOWN-PAYMENT-%s" % uuid4().hex[:10]
        description = order.name or order_reference
        response = self.provider_id.sudo()._velox_sale_vault_card(
            self.token_id.sudo(),
            amount=self.amount,
            order_reference=order_reference,
            description=description,
        )
        transaction_id = self.provider_id._velox_extract_transaction_id(response)

        if not self.provider_id._velox_is_approved(response):
            message = self.provider_id._velox_get_error_message(response)
            self._mark_charge_failed(message)
            raise UserError(_("Velox charge failed: %s") % message)

        # 2. Card approved: confirm the quotation, record the deposit.
        try:
            if order.state in ("draft", "sent"):
                order.sudo().action_confirm()
            if order.state != "sale":
                raise UserError(_("The order could not be confirmed."))
            self._mh_create_velox_deposit(transaction_id)
        except Exception as error:
            order.message_post(body=_(
                "Velox card deposit was APPROVED on the card, but Odoo could not record the "
                "deposit automatically. Record a customer payment for %(amount).2f %(currency)s "
                "against this order by hand.<br/>Velox transaction ID: %(transaction)s<br/>"
                "Error: %(error)s",
                amount=self.amount,
                currency=self.currency_id.name,
                transaction=transaction_id or "",
                error=error,
            ))
            raise

        order.message_post(body=_(
            "Velox card deposit recorded as a customer credit on this order.<br/>"
            "Card: %(card)s<br/>Amount: %(amount).2f %(currency)s<br/>"
            "Velox transaction ID: %(transaction)s",
            card=self.token_id._mh_velox_display_name() if self.token_id else "",
            amount=self.amount,
            currency=self.currency_id.name,
            transaction=transaction_id or "",
        ))
        return self._return_to_record(order)

    def _mh_create_velox_deposit(self, transaction_id):
        """Create a posted customer deposit tagged to the order.

        Routes to the provider's brand-aware landing line (AMEX to its own
        account when configured) and stamps the card used, matching a full Velox
        charge. Applies to an already-posted invoice immediately.
        """
        self.ensure_one()
        order = self.sale_order_id
        Payment = self.env["account.payment"]

        try:
            line = self.provider_id._mh_resolve_payment_method_line(
                token=self.token_id,
                journal=self.journal_id,
                payment_type="inbound",
            )
        except Exception:  # noqa: BLE001 - routing is best-effort, never blocks
            _logger.exception("mh_payment: could not resolve a deposit method line for Velox")
            line = self.env["account.payment.method.line"]

        vals = {
            "payment_type": "inbound",
            "partner_type": "customer",
            "partner_id": (order.partner_invoice_id or order.partner_id).id,
            "amount": self.amount,
            "date": fields.Date.context_today(self),
            "journal_id": self.journal_id.id,
            "memo": order.name,
            "amh_sale_order_id": order.id,
        }
        if line:
            vals["payment_method_line_id"] = line.id

        payment = Payment.create(vals)
        payment.action_post()

        display = self.token_id._mh_velox_display_name() if self.token_id else ""
        if display and "amh_card_display" in payment._fields and not payment.amh_card_display:
            payment.amh_card_display = display

        invoices = order.invoice_ids.filtered(
            lambda move: move.move_type == "out_invoice" and move.state == "posted"
        )
        if invoices and hasattr(invoices, "_amh_apply_order_deposits"):
            invoices._amh_apply_order_deposits()
        return payment
