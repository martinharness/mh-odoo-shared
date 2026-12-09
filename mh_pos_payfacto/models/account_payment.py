"""Store the card used on a backend PayFacto / 360 terminal charge.

A terminal charge from the backend wizard registers a plain ``account.payment``
(no ``payment.transaction``), so there was nowhere the card brand and last-4 were
kept - the payment read only as "Card Present (Terminal)". The charge wizard now
passes a customer-facing label ("AMEX .... 0005 . exp 02/29", with real bullet /
middot glyphs) through the context when it registers the payment; this stores it
on the payment so the invoice / order documents can show which card was used.
"""

from odoo import api, fields, models

# Context key the PayFacto charge routing sets when it registers the payment.
CARD_DISPLAY_CONTEXT_KEY = "mh_payfacto_card_display"


class AccountPayment(models.Model):
    _inherit = "account.payment"

    amh_card_display = fields.Char(
        string="Terminal Card Used",
        copy=False,
        help="Brand and last-4 of the card charged on the terminal, captured from "
        "the terminal response. Shown as the payment reference on the customer's "
        "order and invoice.",
    )
    amh_card_used_display = fields.Char(
        string="Card Used",
        compute="_compute_amh_card_used_display",
        help="Brand and last-4 of the card used for this payment, for display on "
        "the payment form. Prefers the card captured on the backend terminal "
        "charge (amh_card_display); otherwise falls back to an online Velox "
        "transaction's card or the saved card on file, whichever recorded one.",
    )

    @api.depends("amh_card_display", "payment_transaction_id", "payment_token_id")
    def _compute_amh_card_used_display(self):
        """One read-only 'Card Used' value for the payment form.

        Terminal charges keep the card on ``amh_card_display`` (this module).
        Online Velox charges keep it on the linked transaction, and saved cards
        can build one from the token - both live in ``mh_payment`` and are read
        defensively so this module still works without it.
        """
        for payment in self:
            display = payment.amh_card_display or ""
            if not display and payment.payment_transaction_id:
                display = getattr(
                    payment.payment_transaction_id, "mh_velox_card_display", False
                ) or ""
            if not display and payment.payment_token_id:
                token = payment.payment_token_id
                if hasattr(token, "_mh_velox_card_summary"):
                    try:
                        display = token._mh_velox_card_summary() or ""
                    except Exception:  # noqa: BLE001 - display only, never block
                        display = ""
            payment.amh_card_used_display = display or False

    @api.model_create_multi
    def create(self, vals_list):
        payments = super().create(vals_list)
        display = self.env.context.get(CARD_DISPLAY_CONTEXT_KEY)
        if display:
            for payment in payments:
                if not payment.amh_card_display:
                    payment.amh_card_display = display
        return payments
