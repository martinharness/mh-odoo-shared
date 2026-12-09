"""Let a terminal payment method say where its backend charges land.

In the POS itself the landing account comes from ``outstanding_account_id`` on
the payment method, which the session closing entry uses directly. Charges taken
from the backend wizard go through ``account.payment.register`` instead, which
knows nothing about ``pos.payment.method`` and falls back to the journal's
lowest-sequence line - normally "Manual Payment". The same terminal therefore
settled into two different accounts depending on where it was operated.

This field closes that gap: point it at the method line whose outstanding
account matches the terminal's, and both paths agree.

A second line handles American Express: because AMEX settles in its own payout,
a backend AMEX charge is routed to its own landing account (the same one a
card-not-present AMEX charge uses), instead of the regular card-present account.
"""

from odoo import fields, models


class PosPaymentMethod(models.Model):
    _inherit = "pos.payment.method"

    mh_backend_payment_method_line_id = fields.Many2one(
        comodel_name="account.payment.method.line",
        string="Backend Landing Method Line",
        domain="[('payment_type', '=', 'inbound'), ('journal_id', '!=', False)]",
        help="Method line used when a terminal charge is registered from the backend wizard rather "
             "than the Point of Sale. Set it to the line whose outstanding account matches this "
             "method's Outstanding Account, so a charge lands in the same place wherever it was "
             "taken. Leave empty to keep Odoo's default for the journal.",
    )
    mh_amex_backend_payment_method_line_id = fields.Many2one(
        comodel_name="account.payment.method.line",
        string="AMEX Backend Landing Method Line",
        domain="[('payment_type', '=', 'inbound'), ('journal_id', '!=', False)]",
        help="Used instead of the regular backend line when the card charged on the terminal is an "
             "American Express card, so AMEX settles into its own receivable account (the same one "
             "a card-not-present AMEX charge uses) and reconciles against its own payout. Leave "
             "empty to send AMEX to the regular backend line.",
    )
