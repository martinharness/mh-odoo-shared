from odoo import fields, models


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    mh_etransfer_email = fields.Char(
        string="e-Transfer Recipient Email",
        help=(
            "Interac e-Transfer address customers send payment to when they pay a quotation "
            "through this provider. Setting this marks the provider as the e-Transfer option "
            "in quotation emails, which then ask the customer to include the order reference "
            "in the e-Transfer message so accounting can match the payment."
        ),
    )
    mh_paypal_me_username = fields.Char(
        string="PayPal.Me Username",
        help=(
            "PayPal.Me handle (the part after paypal.me/). When set, quotation emails paid "
            "through this provider show a 'Pay with PayPal' button linking to "
            "paypal.me/<username>/<amount>, and the provider is treated as the PayPal option."
        ),
    )
    mh_paypal_me_currency = fields.Char(
        string="PayPal.Me Currency Code",
        help=(
            "Optional 3-letter currency code appended to the PayPal.Me amount, e.g. CAD gives "
            "paypal.me/<username>/100.00CAD. Leave empty to let PayPal use your account's "
            "primary currency."
        ),
    )
