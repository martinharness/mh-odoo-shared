"""Capture the card used on an online Velox charge (brand + last-4).

An online card charge - a public-quote payment or a website checkout - returns
the masked card in the Velox response, but the transaction only kept the gateway
transaction id. A guest one-time card leaves no saved token, so the brand and
last-4 were lost and the payment read only as "Credit Card".

This captures a customer-facing card label ("Visa •••• 1111 · exp 12/28")
from the Velox response onto the transaction, so the deposit / payment shows
which card was used. It is best-effort: if the response carries no card fields
the label is left empty and nothing downstream changes. The format mirrors
payment.token._mh_velox_card_summary so a one-time online card reads the same as
a saved card.
"""

from odoo import fields, models

from odoo.addons.mh_payment.models.payment_token import MH_CARD_BRAND_LABELS

# Masked-card glyphs, matching payment.token._mh_velox_card_summary.
CARD_BULLETS = "••••"
CARD_MIDDOT = "·"


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    mh_velox_card_display = fields.Char(
        string="Card Used",
        copy=False,
        help="Brand and last-4 of the card charged, read from the Velox response "
        "(e.g. Visa followed by the last four digits). Shown as the payment "
        "reference on the customer's order and invoice.",
    )

    def _mh_format_card_display(self, details):
        """Build "Visa •••• 1111 · exp 12/28" from card details.

        Mirrors payment.token._mh_velox_card_summary. Returns '' when no last-4
        is available.
        """
        details = details or {}
        last4 = (details.get("last4") or "").strip()
        if not last4:
            return ""
        brand = (details.get("brand") or "").strip()
        label = MH_CARD_BRAND_LABELS.get(brand.lower()) if brand else ""
        if not label:
            label = brand.title() if brand else "Card"
        display = "%s %s %s" % (label, CARD_BULLETS, last4)
        month = (details.get("expiry_month") or "").strip()
        year = (details.get("expiry_year") or "").strip()
        if month and year:
            display = "%s %s exp %s/%s" % (display, CARD_MIDDOT, month, year[-2:])
        return display

    def _apply_updates(self, payment_data):
        # Capture the card BEFORE super() so it is stored on the transaction
        # regardless of when the payment gets created. Best-effort only - a
        # missing or odd response must never interrupt a real payment.
        if self.provider_code == "velox":
            try:
                details = self.provider_id._velox_extract_card_details(payment_data)
                display = self._mh_format_card_display(details)
                if display:
                    self.mh_velox_card_display = display
            except Exception:  # noqa: BLE001 - display only, never block a payment
                pass
        return super()._apply_updates(payment_data)
