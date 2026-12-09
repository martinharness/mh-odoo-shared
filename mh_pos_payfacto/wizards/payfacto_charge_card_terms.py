"""Let the terminal charge through mh_payment's Credit Card terms guard.

The terminal wizard confirms the invoice and charges the card straight away,
so its posting carries ``mh_card_terms_payment_now`` - the key the guard in
mh_payment (account_move_card_terms_guard.py) honours. A plain context key, so
this module still installs without mh_payment.
"""

from odoo import models

CARD_TERMS_BYPASS_KEY = "mh_card_terms_payment_now"


class PayFactoChargeWizardCardTerms(models.TransientModel):
    _inherit = "mh.payfacto.charge.wizard"

    def _post_invoices(self, invoices):
        return super()._post_invoices(
            invoices.with_context(**{CARD_TERMS_BYPASS_KEY: True})
        )
