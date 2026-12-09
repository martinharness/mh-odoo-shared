import logging

from dateutil.relativedelta import relativedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

# Tidy display labels for the brand strings Velox/EBMS hand us ("visa", "MC"...).
MH_CARD_BRAND_LABELS = {
    "visa": "Visa",
    "mastercard": "Mastercard",
    "master": "Mastercard",
    "mc": "Mastercard",
    "amex": "Amex",
    "american express": "Amex",
    "americanexpress": "Amex",
    "discover": "Discover",
    "diners": "Diners Club",
    "dinersclub": "Diners Club",
    "diners club": "Diners Club",
    "jcb": "JCB",
    "unionpay": "UnionPay",
    "maestro": "Maestro",
}


class PaymentToken(models.Model):
    _inherit = "payment.token"

    velox_customer_vault_id = fields.Char(
        string="Velox Customer Vault ID",
        index=True,
        help="Velox Customer Vault reference for this saved card.",
    )
    velox_card_brand = fields.Char(string="Card Brand")
    velox_card_last4 = fields.Char(string="Last 4")
    velox_expiry_month = fields.Char(string="Expiry Month")
    velox_expiry_year = fields.Char(string="Expiry Year")
    velox_billing_partner_id = fields.Many2one(
        "res.partner",
        string="Velox Billing Contact",
    )
    velox_verification_state = fields.Selection(
        [
            ("not_verified", "Not Verified"),
            ("verified", "Verified"),
            ("failed", "Failed"),
        ],
        string="Velox Verification",
        default="not_verified",
        copy=False,
    )
    velox_verification_transaction_id = fields.Char(
        string="Velox Verification Transaction ID",
        copy=False,
    )
    velox_verification_void_transaction_id = fields.Char(
        string="Velox Verification Void Transaction ID",
        copy=False,
    )
    velox_verified_at = fields.Datetime(
        string="Velox Verified At",
        copy=False,
    )
    velox_verification_note = fields.Char(
        string="Verification Note",
        copy=False,
        help="Set when a verification was accepted or refused under unusual circumstances, "
             "for example when the processor answered with its duplicate-transaction check.",
    )

    # === Card expiry ============================================================
    # `mh_card_expiry_date` is stored (it only moves when the card's month/year
    # changes) so it can be used in search filters and domains. The *status*
    # derived from it moves with the calendar, so it is computed on the fly.

    mh_card_expiry_date = fields.Date(
        string="Card Valid Until",
        compute="_compute_mh_card_expiry",
        store=True,
        help="Last day of the month printed on the card. A card is usable through the end of that month.",
    )
    mh_card_expiry_display = fields.Char(
        string="Expires",
        compute="_compute_mh_card_expiry",
        store=True,
        help="Expiry month/year as printed on the card, e.g. 02/28.",
    )
    mh_card_expiry_status = fields.Selection(
        [
            ("unknown", "No Expiry on File"),
            ("valid", "Valid"),
            ("expiring", "Expiring Soon"),
            ("expired", "Expired"),
        ],
        string="Card Status",
        compute="_compute_mh_card_expiry_status",
        help="Expiring Soon covers cards that run out this month or next month.",
    )
    mh_card_expiry_label = fields.Char(
        string="Card Status Note",
        compute="_compute_mh_card_expiry_status",
    )
    mh_card_summary = fields.Char(
        string="Card",
        compute="_compute_mh_card_summary",
        help="Human-readable card summary, e.g. Visa •••• 1111 · exp 02/28.",
    )

    # === COMPUTE METHODS ========================================================

    @api.depends("velox_expiry_month", "velox_expiry_year")
    def _compute_mh_card_expiry(self):
        for token in self:
            month, year = token._mh_parse_expiry()
            if not month or not year:
                token.mh_card_expiry_date = False
                token.mh_card_expiry_display = False
                continue
            first_of_month = fields.Date.to_date("%04d-%02d-01" % (year, month))
            token.mh_card_expiry_date = first_of_month + relativedelta(months=1, days=-1)
            token.mh_card_expiry_display = "%02d/%02d" % (month, year % 100)

    @api.depends("mh_card_expiry_date")
    def _compute_mh_card_expiry_status(self):
        today = fields.Date.context_today(self)
        # Last day of next month: anything up to here counts as "expiring soon".
        soon_limit = today + relativedelta(day=1, months=2, days=-1)
        for token in self:
            expiry = token.mh_card_expiry_date
            printed = token.mh_card_expiry_display or ""
            if not expiry:
                token.mh_card_expiry_status = "unknown"
                token.mh_card_expiry_label = ""
            elif expiry < today:
                token.mh_card_expiry_status = "expired"
                token.mh_card_expiry_label = _("Expired %s", printed)
            elif expiry <= soon_limit:
                token.mh_card_expiry_status = "expiring"
                token.mh_card_expiry_label = _("Expires %s", printed)
            else:
                token.mh_card_expiry_status = "valid"
                token.mh_card_expiry_label = ""

    @api.depends(
        "velox_card_brand",
        "velox_card_last4",
        "payment_details",
        "mh_card_expiry_display",
    )
    def _compute_mh_card_summary(self):
        for token in self:
            token.mh_card_summary = token._mh_velox_card_summary()

    # Redeclares the parent's dependencies (an override replaces them) and adds
    # the Velox card fields the display name is actually built from.
    @api.depends(
        "payment_details",
        "create_date",
        "velox_card_brand",
        "velox_card_last4",
        "mh_card_expiry_date",
        "mh_card_expiry_display",
    )
    def _compute_display_name(self):
        return super()._compute_display_name()

    # === HELPERS ================================================================

    def _mh_parse_expiry(self):
        """Return (month, year) as integers, or (0, 0) when unusable.

        Handles the two shapes that reach us: a 2-digit year from EBMS/Velox
        ("28") and a 4-digit year ("2028").
        """
        self.ensure_one()
        raw_month = "".join(ch for ch in (self.velox_expiry_month or "") if ch.isdigit())
        raw_year = "".join(ch for ch in (self.velox_expiry_year or "") if ch.isdigit())
        if not raw_month or not raw_year:
            return 0, 0
        try:
            month = int(raw_month)
            year = int(raw_year)
        except ValueError:
            return 0, 0
        if len(raw_year) <= 2:
            year += 2000
        if not 1 <= month <= 12 or not 2000 <= year <= 2099:
            return 0, 0
        return month, year

    def _mh_card_brand_label(self):
        self.ensure_one()
        brand = (self.velox_card_brand or "").strip()
        if not brand:
            return ""
        return MH_CARD_BRAND_LABELS.get(brand.lower(), brand.title() if brand.islower() else brand)

    def _mh_velox_card_summary(self, include_expiry=True):
        """`Visa •••• 1111 · exp 02/28` — the customer-facing card description."""
        self.ensure_one()
        parts = [self._mh_card_brand_label() or _("Card")]
        last4 = self.velox_card_last4 or self.payment_details or ""
        if last4:
            parts.append("•••• %s" % last4)
        summary = " ".join(parts)
        if include_expiry and self.mh_card_expiry_display:
            summary = "%s · %s" % (summary, _("exp %s", self.mh_card_expiry_display))
        return summary

    def _mh_velox_is_expired(self):
        self.ensure_one()
        return self.mh_card_expiry_status == "expired"

    def _mh_velox_display_name(self):
        """Card summary plus an expiry marker, used anywhere a card is picked."""
        self.ensure_one()
        summary = self._mh_velox_card_summary()
        status = self.mh_card_expiry_status
        if status == "expired":
            return _("%(card)s — EXPIRED", card=summary)
        if status == "expiring":
            return _("%(card)s — expires soon", card=summary)
        return summary

    def _build_display_name(self, *args, max_length=34, should_pad=True, **kwargs):
        self.ensure_one()
        if self.provider_code == "velox":
            return self._mh_velox_display_name()
        return super()._build_display_name(
            *args,
            max_length=max_length,
            should_pad=should_pad,
            **kwargs,
        )

    def _handle_archiving(self):
        """Archive/remove Velox cards safely.

        Odoo's payment.token.write(active=False) calls this method before
        archiving. For Velox cards, this is where we attempt to remove the
        matching Customer Vault record.
        """
        super()._handle_archiving()

        if self.env.context.get("skip_velox_vault_delete"):
            return

        for token in self.filtered(lambda t: t.provider_code == "velox" and t.provider_ref):
            try:
                token.provider_id._velox_delete_customer_vault(token)
            except Exception:
                _logger.exception(
                    "Unable to delete Velox vault record while archiving token %s",
                    token.id,
                )

    def action_mh_velox_remove_card(self):
        """Backend user action: remove a Velox card from future use."""
        velox_tokens = self.filtered(lambda token: token.provider_code == "velox")
        non_velox_tokens = self - velox_tokens

        if non_velox_tokens:
            raise UserError(_("Only Velox cards can be removed with this action."))

        if not velox_tokens:
            return {"type": "ir.actions.client", "tag": "reload"}

        partners = velox_tokens.mapped("partner_id")
        velox_tokens.write({"active": False})

        if len(partners) == 1:
            partner = partners[:1]
            return {
                "type": "ir.actions.act_window",
                "name": _("Saved Payment Methods"),
                "res_model": "payment.token",
                "view_mode": "list,form",
                "domain": [
                    ("provider_id.code", "=", "velox"),
                    ("partner_id", "=", partner.id),
                ],
                "context": {
                    "default_partner_id": partner.id,
                    "active_test": False,
                },
                "target": "current",
            }

        return {"type": "ir.actions.client", "tag": "reload"}

    def unlink(self):
        """Preserve audit trail for Velox cards.

        Staff should remove/disable saved Velox cards by archiving them through
        Remove Velox Card, not by deleting the payment.token row.
        """
        velox_tokens = self.filtered(lambda token: token.provider_code == "velox")
        allow_unlink = (
            self.env.context.get("allow_velox_token_unlink")
            or self.env.context.get("module_uninstall")
        )

        if velox_tokens and not allow_unlink:
            raise UserError(_(
                "Velox cards should be removed, not deleted. "
                "Open the saved payment method and click Remove Velox Card so Odoo keeps its history "
                "and the Velox Customer Vault token is removed."
            ))

        return super().unlink()
