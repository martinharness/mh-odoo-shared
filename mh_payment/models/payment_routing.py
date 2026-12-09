"""Route card charges to the right payment method line, and so to the right GL account.

A payment lands in a GL account because of the ``account.payment.method.line``
it is booked on: that line carries ``payment_account_id``, the outstanding /
landing account. Two paths in this module were not choosing a line at all:

* the backend "Charge Velox Card" and refund wizards call
  ``account.payment.register`` with a journal only, so Odoo fell back to the
  journal's lowest-sequence line - normally "Manual Payment" - and a card
  charge landed in Outstanding Receipts instead of the card landing account.
  A charge taken on the website landed correctly; the same charge taken from
  the Sales Order button did not;
* every Velox charge used one line, so American Express - which the processor
  settles in a separate payout - could not be split off to its own account.

Both are fixed here without editing the wizards. The provider resolves the
line, and ``account.payment.register`` picks it up from the context, so any
current or future caller that goes through the register wizard is covered.

Refunds are routed to the *outbound* line carrying the same landing account,
so a refunded card charge reduces the same balance the payout clears rather
than landing in Outstanding Payments.
"""

import logging

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

# Context key read by the account.payment.register override below.
FORCED_LINE_CONTEXT_KEY = "mh_forced_payment_method_line_id"

# payment.token.velox_card_brand is populated lowercase by the EBMS token
# migration ("visa", "mastercard", "amex", "discover"). Normalised before
# comparison, so other capitalisations and spellings still match.
AMEX_BRANDS = ("amex", "americanexpress")


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    mh_payment_method_line_id = fields.Many2one(
        comodel_name="account.payment.method.line",
        string="Card Landing Method Line",
        domain="[('payment_type', '=', 'inbound'), ('journal_id', '!=', False)]",
        help="Payment method line used when an Odoo payment is registered for a card charged "
             "through this provider. Its outstanding account is where the charge lands until the "
             "processor's payout is reconciled. Leave empty to use the line Odoo created for this "
             "provider.",
    )
    mh_amex_payment_method_line_id = fields.Many2one(
        comodel_name="account.payment.method.line",
        string="AMEX Landing Method Line",
        domain="[('payment_type', '=', 'inbound'), ('journal_id', '!=', False)]",
        help="Used instead of the regular line when the card being charged is an American Express "
             "card, so AMEX settles into its own landing account and reconciles against its own "
             "payout. Leave empty to send AMEX to the regular card account.",
    )

    @api.model
    def _mh_is_amex_brand(self, brand):
        """Return True for any spelling of American Express we might be handed."""
        return (brand or "").lower().replace("_", "").replace("-", "").replace(" ", "") in AMEX_BRANDS

    def _mh_outbound_counterpart_line(self, line):
        """Return the outbound line on the same journal with the same landing account.

        A card refund has to reverse out of the account the charge landed in,
        otherwise the processor's net payout will not reconcile. Matching on the
        landing account means no extra configuration to keep in step.
        """
        if not line or not line.journal_id or not line.payment_account_id:
            return self.env["account.payment.method.line"]
        return self.env["account.payment.method.line"].search([
            ("journal_id", "=", line.journal_id.id),
            ("payment_type", "=", "outbound"),
            ("payment_account_id", "=", line.payment_account_id.id),
        ], limit=1)

    def _mh_resolve_payment_method_line(
        self, token=None, card_brand=None, journal=None, payment_type="inbound"
    ):
        """Return the method line a charge on this provider should be booked on.

        Returns an empty recordset when nothing sensible can be resolved, in
        which case callers must leave Odoo's own default alone.
        """
        self.ensure_one()
        Line = self.env["account.payment.method.line"]

        journal = journal or self.journal_id
        if not journal:
            return Line

        brand = card_brand if card_brand is not None else (token.velox_card_brand if token else False)

        line = Line
        if self._mh_is_amex_brand(brand):
            line = self.mh_amex_payment_method_line_id
        if not line:
            line = self.mh_payment_method_line_id
        if not line:
            # Fall back to the line Odoo maintains for this provider.
            line = Line.search([
                ("payment_provider_id", "=", self.id),
                ("journal_id", "=", journal.id),
                ("payment_type", "=", "inbound"),
            ], limit=1)

        if not line or line.journal_id != journal:
            return Line

        if payment_type == "outbound":
            return self._mh_outbound_counterpart_line(line)
        return line


class AccountPaymentRegister(models.TransientModel):
    _inherit = "account.payment.register"

    @api.model_create_multi
    def create(self, vals_list):
        """Apply the method line requested through the context.

        Callers that only know the journal can put a line id in the context and
        have it applied here, which keeps the routing logic out of the charge
        wizards. An explicit ``payment_method_line_id`` in the values always
        wins, and a line belonging to another journal is ignored rather than
        raising in the middle of a charge that has already been approved by the
        gateway.
        """
        forced_line_id = self.env.context.get(FORCED_LINE_CONTEXT_KEY)
        if forced_line_id:
            forced_line = self.env["account.payment.method.line"].browse(forced_line_id).exists()
            for vals in vals_list:
                if vals.get("payment_method_line_id") or not forced_line:
                    continue
                journal_id = vals.get("journal_id")
                if journal_id and forced_line.journal_id.id != journal_id:
                    _logger.info(
                        "mh_payment: ignoring forced payment method line %s, it belongs to "
                        "journal %s and the payment is being registered on journal %s.",
                        forced_line.display_name, forced_line.journal_id.id, journal_id,
                    )
                    continue
                vals["payment_method_line_id"] = forced_line.id
        return super().create(vals_list)


class PaymentTransaction(models.Model):
    _inherit = "payment.transaction"

    def _create_payment(self, **extra_create_values):
        """Route an online Velox charge by card brand.

        Core picks the line whose ``payment_provider_id`` is this provider, which
        is right for Visa/Mastercard/Discover but sends AMEX to the same account.
        When the transaction carries a saved card we know the brand up front and
        can send it to the AMEX line instead.

        A one-time card entered at checkout has no token, so its brand is unknown
        here and it keeps the regular card line.
        """
        if (
            self.provider_code == "velox"
            and "payment_method_line_id" not in extra_create_values
            and self.token_id
        ):
            line = self.provider_id._mh_resolve_payment_method_line(
                token=self.token_id,
                journal=self.provider_id.journal_id,
            )
            if line:
                extra_create_values["payment_method_line_id"] = line.id
        return super()._create_payment(**extra_create_values)
