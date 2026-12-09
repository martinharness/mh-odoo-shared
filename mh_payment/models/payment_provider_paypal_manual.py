"""Give the PayPal (Manual) provider its own "PayPal" payment method.

PayPal (Manual) is a custom wire-transfer style provider; Odoo linked it to the
e-Transfer payment method when it was created, so the checkout showed the
Interac logo beside PayPal. The link cannot be changed from the form, so the
module sets it: every custom wire-transfer provider with "PayPal" in its name
uses mh_payment.payment_method_paypal_manual (PayPal logo) and nothing else.
"""

from odoo import Command, api, models


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    @api.model
    def _mh_link_paypal_manual_payment_method(self):
        method = self.env.ref("mh_payment.payment_method_paypal_manual", raise_if_not_found=False)
        if not method:
            return
        providers = self.sudo().with_context(active_test=False).search([
            ("code", "=", "custom"),
            ("custom_mode", "=", "wire_transfer"),
            ("name", "ilike", "paypal"),
        ])
        for provider in providers:
            if provider.payment_method_ids != method:
                provider.payment_method_ids = [Command.set(method.ids)]
