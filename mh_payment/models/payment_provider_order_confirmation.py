from odoo import fields, models


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    mh_confirm_sale_order = fields.Boolean(
        string="Confirm Sales Order at Checkout",
        help=(
            "Turn the customer's quotation into a confirmed sales order as soon as they "
            "check out with this provider, instead of leaving it as a quotation waiting "
            "for payment.\n\n"
            "Switch this ON for approved credit-term providers (Net 15, Net 20, Net 30, "
            "Due on Receipt, Customer Direct Payment...) where the order is cleared to be "
            "picked and shipped before the money arrives; the payment is collected later "
            "against the invoice.\n\n"
            "Leave it OFF where payment is expected before fulfilment (e-Transfer, Wire "
            "Transfer, PayPal), so the order stays a quotation until accounting records "
            "the payment.\n\n"
            "This has no effect on the Velox credit card flow, which already confirms the "
            "order at checkout and charges the card at shipping."
        ),
    )
