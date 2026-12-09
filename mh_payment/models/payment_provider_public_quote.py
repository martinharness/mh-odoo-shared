from odoo import fields, models


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    mh_show_on_public_quote = fields.Boolean(
        string="Show on Public Quote Pay Order",
        help=(
            "Offer this provider to logged-out customers paying a quotation from their "
            "quotation link, alongside the Velox credit card option. The provider does "
            "not need to be published on the website, so it can stay hidden from the "
            "website checkout."
        ),
    )
