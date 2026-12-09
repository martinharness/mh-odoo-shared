from odoo import fields, models


class AccountPaymentTerm(models.Model):
    _inherit = "account.payment.term"

    website_payment_provider_id = fields.Many2one(
        "payment.provider",
        string="Website Payment Provider",
        help=(
            "Website checkout shows this provider for customers using this payment term. "
            "Credit Card through Velox is always offered separately when Velox is enabled."
        ),
    )
    mh_card_charge_required = fields.Boolean(
        string="Charge Card Before Invoicing",
        help=(
            "Customer invoices on this payment term cannot be confirmed until the "
            "card is charged. Use Charge Velox Card (Pay & Process / Pay Invoice), "
            "the terminal, or Counter Sale - they confirm the invoice and take the "
            "payment in one step. Set on the Credit Card term."
        ),
    )
