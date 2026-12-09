from odoo import _, models
from odoo.exceptions import ValidationError


class PaymentProviderVeloxRefund(models.Model):
    _inherit = "payment.provider"

    def _velox_refund_transaction(
        self,
        transaction_id,
        amount,
        order_reference=None,
        description=None,
    ):
        """Refund a previous Velox transaction.

        Velox's Payment API uses type=refund with the original gateway
        transaction ID. The amount sent to the gateway is always positive.
        """
        self.ensure_one()
        if not transaction_id:
            raise ValidationError(_("Missing original Velox transaction ID to refund."))

        payload = {
            "type": "refund",
            "transactionid": transaction_id,
            "amount": self._velox_amount_to_string(abs(amount)),
        }
        return self._velox_request(payload, operation_label="refund")

    def _velox_credit_vault_card(
        self,
        token,
        amount,
        order_reference=None,
        description=None,
    ):
        """Issue a standalone credit to a saved Velox Customer Vault card.

        This is used only when Odoo cannot identify a directly linked original
        Velox transaction to refund. Some processors disable standalone credits;
        in that case Velox rejects the request and Odoo leaves the prepared
        credit note unpaid for review.
        """
        self.ensure_one()
        if not token:
            raise ValidationError(_("Missing payment token."))
        if not token.provider_ref:
            raise ValidationError(_(
                "The selected payment token does not have a Velox vault reference."
            ))

        payload = {
            "type": "credit",
            "customer_vault_id": token.provider_ref,
            "amount": self._velox_amount_to_string(abs(amount)),
            "payment": "creditcard",
        }
        if order_reference:
            payload["orderid"] = order_reference
        if description:
            payload["order_description"] = description
        return self._velox_request(payload, operation_label="credit")
