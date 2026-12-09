"""Route backend terminal charges/refunds, and record the card used.

``mh.payfacto.charge.wizard`` registers its payment with a journal only, so a
charge taken from the Sales Order or Invoice button landed on the journal's
lowest-sequence method line instead of the account the same terminal settles
into from the Point of Sale.

The line configured on the terminal payment method is passed down through the
context, which ``account.payment.register`` applies. American Express is routed
to its own landing line (the card-not-present AMEX account) when configured, so
AMEX settles into its own receivable. A Counter Sale refund is routed to the
outgoing line carrying the same account, so it reduces the same balance the
processor's payout clears.

The terminal response carries the card (CardType / Last4 / ExpDate); a clean
"AMEX .... 0005 . exp 02/29" label (real glyphs) is passed through the context
so the registered payment records which card was used.

Imported last in ``wizards/__init__.py`` so ``super()`` still reaches the other
wizard layers.
"""

import json
import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

# Same key mh_payment uses. Both modules apply it to account.payment.register,
# which is harmless - whichever override runs first sets the value and the other
# sees it is already set - and it keeps this module independent of mh_payment.
FORCED_LINE_CONTEXT_KEY = "mh_forced_payment_method_line_id"

# Context key read by account.payment.create (see models/account_payment.py).
CARD_DISPLAY_CONTEXT_KEY = "mh_payfacto_card_display"

# Masked-card glyphs, matching the rest of the AMH card displays.
CARD_BULLETS = "••••"
CARD_MIDDOT = "·"

# PayFacto / 360 CardType values normalised (lowercased, punctuation stripped)
# mapped to the label shown to the customer.
CARD_BRAND_LABELS = {
    "amex": "AMEX",
    "americanexpress": "AMEX",
    "visa": "Visa",
    "mastercard": "Mastercard",
    "mc": "Mastercard",
    "master": "Mastercard",
    "discover": "Discover",
    "debit": "Debit",
    "interac": "Interac",
    "interacdebit": "Interac",
}

AMEX_KEYS = ("amex", "americanexpress")


def _normalise_brand(card_type):
    return (card_type or "").strip().lower().replace(" ", "").replace("-", "").replace("_", "")


class AccountPaymentRegister(models.TransientModel):
    _inherit = "account.payment.register"

    @api.model_create_multi
    def create(self, vals_list):
        """Apply the method line requested through the context.

        An explicit value in the values always wins, and a line belonging to
        another journal is ignored rather than raising in the middle of a charge
        the terminal has already approved.
        """
        forced_line_id = self.env.context.get(FORCED_LINE_CONTEXT_KEY)
        if forced_line_id:
            forced_line = self.env["account.payment.method.line"].browse(forced_line_id).exists()
            for vals in vals_list:
                if vals.get("payment_method_line_id") or not forced_line:
                    continue
                journal_id = vals.get("journal_id")
                if journal_id and forced_line.journal_id.id != journal_id:
                    continue
                vals["payment_method_line_id"] = forced_line.id
        return super().create(vals_list)


class PayFactoChargeWizardPaymentRouting(models.TransientModel):
    _inherit = "mh.payfacto.charge.wizard"

    # Latest terminal response, stashed by the charge/refund overrides so the
    # payment-registration step can read the card details it carries.
    mh_last_response_json = fields.Text(copy=False)

    def _charge_terminal(self):
        payload, response = super()._charge_terminal()
        self.mh_last_response_json = json.dumps(response or {}, sort_keys=True)
        return payload, response

    def _refund_terminal(self):
        payload, response = super()._refund_terminal()
        self.mh_last_response_json = json.dumps(response or {}, sort_keys=True)
        return payload, response

    def _mh_latest_response(self):
        self.ensure_one()
        if not self.mh_last_response_json:
            return {}
        try:
            data = json.loads(self.mh_last_response_json)
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    @api.model
    def _mh_is_amex(self, card_type):
        return _normalise_brand(card_type) in AMEX_KEYS

    @api.model
    def _mh_payfacto_card_display(self, response):
        """Build "AMEX .... 0005 . exp 02/29" from a terminal response."""
        response = response or {}
        last4 = "".join(ch for ch in str(response.get("Last4") or "") if ch.isdigit())[-4:]
        if not last4:
            return ""
        brand_raw = (response.get("CardType") or "").strip()
        label = CARD_BRAND_LABELS.get(_normalise_brand(brand_raw))
        if not label:
            label = brand_raw.title() if brand_raw else "Card"
        display = "%s %s %s" % (label, CARD_BULLETS, last4)
        exp = "".join(ch for ch in str(response.get("ExpDate") or "") if ch.isdigit())
        if len(exp) >= 4:
            display = "%s %s exp %s/%s" % (display, CARD_MIDDOT, exp[:2], exp[2:4])
        return display

    def _mh_outbound_counterpart_line(self, line):
        """Return the outgoing line on the same journal with the same landing account."""
        if not line or not line.journal_id or not line.payment_account_id:
            return self.env["account.payment.method.line"]
        return self.env["account.payment.method.line"].search([
            ("journal_id", "=", line.journal_id.id),
            ("payment_type", "=", "outbound"),
            ("payment_account_id", "=", line.payment_account_id.id),
        ], limit=1)

    def _mh_payment_method_line(self, card_type=None):
        self.ensure_one()
        method = self.payment_method_id
        line = method.mh_backend_payment_method_line_id
        # American Express settles on its own payout: send it to its own landing
        # line (the card-not-present AMEX account) when one is configured.
        if self._mh_is_amex(card_type) and method.mh_amex_backend_payment_method_line_id:
            line = method.mh_amex_backend_payment_method_line_id
        if not line or not self.journal_id or line.journal_id != self.journal_id:
            return self.env["account.payment.method.line"]
        if self.posting_option == "counter_refund":
            return self._mh_outbound_counterpart_line(line)
        return line

    def _register_invoice_payment(self, invoices, transaction_id):
        wizard = self
        response = self._mh_latest_response()
        card_type = (response.get("CardType") or "").strip()
        context = {}
        try:
            line = self._mh_payment_method_line(card_type=card_type)
        except Exception:
            # The terminal has already approved at this point; never let the
            # routing lookup be the thing that breaks payment registration.
            _logger.exception(
                "mh_pos_payfacto: could not resolve a payment method line for the terminal charge"
            )
            line = self.env["account.payment.method.line"]
        if line:
            context[FORCED_LINE_CONTEXT_KEY] = line.id
        try:
            card_display = self._mh_payfacto_card_display(response)
        except Exception:  # noqa: BLE001 - display only, never block a payment
            card_display = ""
        if card_display:
            context[CARD_DISPLAY_CONTEXT_KEY] = card_display
        if context:
            wizard = self.with_context(**context)
        return super(
            PayFactoChargeWizardPaymentRouting, wizard
        )._register_invoice_payment(invoices, transaction_id)
