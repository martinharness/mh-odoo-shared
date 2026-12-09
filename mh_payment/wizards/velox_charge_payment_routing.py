"""Send backend Velox charges and refunds to the right landing account.

``mh.velox.charge.wizard`` (and the refund behaviour layered onto it by
``velox_refund_confirm_wizard``) registers its payment with a journal only, so
Odoo fell back to the journal's lowest-sequence method line and every backend
card charge landed in Outstanding Receipts.

This override resolves the line the provider is configured for - taking the
card's brand into account so AMEX lands in its own account - and passes it down
through the context, which ``account.payment.register`` picks up. Nothing in
the charge or refund flow itself changes.

Imported last in ``wizards/__init__.py`` so that ``super()`` reaches the refund
wizard's own ``_register_invoice_payment`` and both paths are covered.
"""

import logging

from odoo import models

from odoo.addons.mh_payment.models.payment_routing import FORCED_LINE_CONTEXT_KEY

_logger = logging.getLogger(__name__)


class VeloxChargeWizardPaymentRouting(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    def _mh_is_refund(self):
        self.ensure_one()
        if hasattr(self, "_is_refund_operation"):
            return self._is_refund_operation()
        return (self.amount or 0.0) < 0

    def _mh_payment_method_line(self):
        """Resolve the method line this charge/refund should be registered on."""
        self.ensure_one()
        if not self.provider_id or not self.journal_id:
            return self.env["account.payment.method.line"]
        return self.provider_id._mh_resolve_payment_method_line(
            token=self.token_id,
            journal=self.journal_id,
            payment_type="outbound" if self._mh_is_refund() else "inbound",
        )

    def _register_invoice_payment(self, invoices, transaction_id):
        wizard = self
        try:
            line = self._mh_payment_method_line()
        except Exception:
            # The card has already been charged at this point; never let the
            # routing lookup be the thing that breaks payment registration.
            _logger.exception("mh_payment: could not resolve a payment method line for the Velox charge")
            line = self.env["account.payment.method.line"]
        if line:
            wizard = self.with_context(**{FORCED_LINE_CONTEXT_KEY: line.id})
        return super(
            VeloxChargeWizardPaymentRouting, wizard
        )._register_invoice_payment(invoices, transaction_id)
