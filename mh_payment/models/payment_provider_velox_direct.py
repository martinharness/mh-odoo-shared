from odoo import _, models
from odoo.exceptions import ValidationError


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    def _velox_sale_payment_token(
        self,
        payment_token,
        amount,
        partner=None,
        order_reference=None,
        description=None,
    ):
        """Charge a one-time Collect.js token without saving a card to Customer Vault."""
        self.ensure_one()
        if not payment_token:
            raise ValidationError(_("Missing Velox payment token."))
        if amount is None or amount <= 0:
            raise ValidationError(_("The Velox charge amount must be greater than zero."))

        payload = {
            "type": "sale",
            "payment": "creditcard",
            "payment_token": payment_token,
            "amount": self._velox_amount_to_string(amount),
        }
        if order_reference:
            payload["orderid"] = order_reference
        if description:
            payload["order_description"] = description

        if partner:
            payload.update({
                "company": partner.commercial_company_name or "",
                "first_name": partner.name or "",
                "address1": partner.street or "",
                "address2": partner.street2 or "",
                "city": partner.city or "",
                "zip": partner.zip or "",
                "country": partner.country_id.code or "",
                "email": partner.email or "",
                "phone": partner.phone or getattr(partner, "mobile", False) or "",
            })
            if partner.state_id:
                payload["state"] = partner.state_id.code or partner.state_id.name or ""

        return self._velox_request(payload, operation_label="public_quote_sale")
