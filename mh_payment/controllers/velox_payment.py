import logging

from markupsafe import Markup

from odoo import _, http
from odoo.exceptions import ValidationError
from odoo.http import request

from odoo.addons.payment import utils as payment_utils

_logger = logging.getLogger(__name__)


class VeloxPaymentController(http.Controller):

    def _mh_log_quote_payment_failure(self, tx_sudo, error):
        """Note a declined/failed Pay Now attempt on the order (and invoice).

        The request is about to fail and roll back, so the note and the
        transaction's error state are committed first; otherwise the attempt
        would leave no trace at all.
        """
        body = Markup(
            "<p><strong>Credit card payment failed - nothing was charged.</strong></p>"
            "<ul><li>Reason: %s</li><li>Amount attempted: %s %s</li><li>Transaction: %s</li></ul>"
        ) % (
            str(error) or error.__class__.__name__,
            "%.2f" % (tx_sudo.amount or 0.0),
            tx_sudo.currency_id.name or "",
            tx_sudo.reference,
        )
        records = tx_sudo.sale_order_ids
        if "invoice_ids" in tx_sudo._fields:
            records = list(records) + list(tx_sudo.invoice_ids)
        try:
            with tx_sudo.env.cr.savepoint():
                for record in records:
                    record.message_post(body=body, message_type="comment", subtype_xmlid="mail.mt_note")
            tx_sudo.env.cr.commit()
        except Exception:
            _logger.exception("Could not log the failed Velox payment on %s", tx_sudo.reference)

    @http.route("/payment/velox/payment", type="jsonrpc", auth="public")
    def velox_payment(self, reference, partner_id, access_token, payment_token):
        """Charge a public quote transaction through Velox Collect.js.

        The transaction is created first through Odoo's standard public sale-order
        transaction route. This route only consumes the one-time Velox token after
        Odoo has generated provider-specific processing values for that transaction.
        """
        if not payment_utils.check_access_token(access_token, reference, partner_id):
            raise ValidationError(_("Received tampered payment request data."))

        tx_sudo = request.env["payment.transaction"].sudo().search([
            ("reference", "=", reference),
            ("provider_code", "=", "velox"),
        ], limit=1)
        if not tx_sudo:
            raise ValidationError(_("Transaction not found."))

        tx_sudo.env.cr.execute(
            "SELECT 1 FROM payment_transaction WHERE id = %s FOR NO KEY UPDATE",
            [tx_sudo.id],
        )
        tx_sudo.invalidate_recordset()

        if tx_sudo.state == "done":
            return
        if tx_sudo.state not in ("draft", "pending", "error"):
            raise ValidationError(_("This transaction can no longer be processed."))

        description = ", ".join(tx_sudo.sale_order_ids.mapped("name")) or tx_sudo.reference
        try:
            response = tx_sudo.provider_id._velox_sale_payment_token(
                payment_token,
                tx_sudo.amount,
                partner=tx_sudo.partner_id,
                order_reference=tx_sudo.reference,
                description=description,
            )
        except Exception as error:
            _logger.exception("Velox public quote payment request failed for %s", tx_sudo.reference)
            tx_sudo._set_error(str(error), extra_allowed_states=("error",))
            self._mh_log_quote_payment_failure(tx_sudo, error)
            raise

        response.update({
            "reference": tx_sudo.reference,
            "amount": tx_sudo.amount,
            "currency_code": tx_sudo.currency_id.name,
        })
        tx_sudo._process("velox", response)
