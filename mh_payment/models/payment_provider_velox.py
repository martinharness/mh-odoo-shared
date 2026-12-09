import logging
import random
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from uuid import uuid4
from urllib.parse import parse_qs

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    code = fields.Selection(
        selection_add=[("velox", "Velox")],
        ondelete={"velox": "set default"},
    )

    velox_private_api_key = fields.Char(
        string="Velox Private API Key",
        groups="base.group_system",
        help="Private Velox API key. This is used only by the Odoo server and must not be exposed publicly.",
    )
    velox_public_tokenization_key = fields.Char(
        string="Velox Public Tokenization Key",
        help="Public Velox tokenization key used by Collect.js in the browser.",
    )
    velox_test_mode = fields.Boolean(
        string="Force Velox Test Mode",
        default=True,
        help="Send test_mode=enabled on Velox API requests. Keep enabled while testing.",
    )
    velox_verification_amount = fields.Monetary(
        string="Card Verification Auth Amount",
        currency_field="main_currency_id",
        default=0.50,
        help="Temporary authorization amount used to verify a card before voiding it.",
    )
    velox_auto_void_verification = fields.Boolean(
        string="Automatically Void Verification Auth",
        default=True,
        help="Immediately void the temporary verification authorization.",
    )
    velox_verification_dup_seconds = fields.Integer(
        string="Verification Duplicate Check Seconds",
        default=0,
        help=(
            "Duplicate-check window override for the temporary verification auth. "
            "Use 0 to omit the override and use the processor default."
        ),
    )
    velox_api_url = fields.Char(
        string="Velox API URL",
        default="https://velox.transactiongateway.com/api/transact.php",
        groups="base.group_system",
    )

    # === Duplicate-transaction defences ========================================
    # Velox/NMI rejects an authorization whose *amount and card* match one it has
    # already seen inside its duplicate window ("Duplicate transaction REFID:…").
    # A fixed $0.50 verification auth on a saved card is, by definition, an exact
    # duplicate of the last one, so a customer who orders twice inside that
    # window gets blocked at checkout. Four independent defences below.

    velox_verification_reverify_days = fields.Integer(
        string="Re-verify Saved Card After (Days)",
        default=90,
        help=(
            "At website checkout, a saved card that was already verified within this many days is "
            "accepted without a new authorization. This is the main protection against the "
            "processor's duplicate-transaction check, and it avoids paying for redundant auths. "
            "Set to 0 to verify on every order."
        ),
    )
    velox_verification_amount_jitter = fields.Boolean(
        string="Vary Verification Amount",
        default=True,
        help=(
            "Randomize the cents of the verification authorization (e.g. $0.63 instead of $0.50). "
            "The processor's duplicate check matches on amount + card, so varying the amount stops "
            "two verifications of the same card from looking identical."
        ),
    )
    velox_verification_dup_retries = fields.Integer(
        string="Duplicate Retry Attempts",
        default=2,
        help="If the processor still answers 'Duplicate transaction', retry this many extra times with a different amount.",
    )
    velox_verification_dup_soft_pass = fields.Boolean(
        string="Accept Duplicate as Verified",
        default=True,
        help=(
            "If every attempt comes back as a duplicate, treat the card as verified rather than "
            "blocking the customer. A duplicate answer means an identical authorization on this "
            "same card went through moments ago, so the card is live. The card is still charged "
            "for real at shipping, where a genuine problem would surface."
        ),
    )
    velox_verification_disable_dup_check = fields.Boolean(
        string="Ask Velox to Skip Duplicate Check",
        default=False,
        help=(
            "Send dup_seconds=0 on the verification auth, asking Velox to skip its duplicate check. "
            "This only works if 'Allow Merchant Override' is enabled on the Velox/NMI account; "
            "otherwise the gateway ignores it."
        ),
    )

    def _compute_feature_support_fields(self):
        """Advertise the Velox capabilities Odoo's payment framework can use."""
        super()._compute_feature_support_fields()
        for provider in self.filtered(lambda p: p.code == "velox"):
            provider.support_tokenization = True
            provider.support_manual_capture = "full_only"
            provider.support_refund = "partial"

    def _velox_ensure_configured(self):
        self.ensure_one()
        if self.code != "velox":
            return
        missing = []
        if not self.velox_private_api_key:
            missing.append(_("Private API Key"))
        if not self.velox_public_tokenization_key:
            missing.append(_("Public Tokenization Key"))
        if not self.velox_api_url:
            missing.append(_("API URL"))
        if missing:
            raise ValidationError(
                _("Velox is missing required configuration: %s") % ", ".join(missing)
            )

    def _velox_prepare_common_payload(self, include_test_mode=True):
        self.ensure_one()
        self._velox_ensure_configured()
        payload = {
            "security_key": self.velox_private_api_key,
        }
        if include_test_mode and self.velox_test_mode:
            payload["test_mode"] = "enabled"
        return payload

    def _velox_gateway_blocked_reason(self):
        """Return a message if Velox API calls must be refused here, else ''.

        Restoring production into a staging or development database copies
        the provider record, and with it whatever gateway credentials it holds:
        a host that neutralizes outgoing email and scheduled actions does not
        neutralize third-party API keys. Any Velox call from such a copy would
        therefore reach the real gateway with the real merchant account, and
        archiving, adding, verifying or charging a card there acts on the SAME
        Customer Vault that production is still pointing at.

        This guard refuses every Velox API call while the database is
        neutralized, so no copy can ever touch live customer-vault data or
        place a live charge. An administrator can set the system parameter
        ``mh_payment.allow_velox_on_neutralized`` to a truthy value to opt a
        copy back in — for the day a copy is deliberately pointed at a Velox
        *sandbox* account.
        """
        icp = self.env["ir.config_parameter"].sudo()
        neutralized = str(icp.get_param("database.is_neutralized") or "").strip().lower()
        if neutralized not in ("1", "true", "t", "yes", "on"):
            return ""
        allow = str(icp.get_param("mh_payment.allow_velox_on_neutralized") or "").strip().lower()
        if allow in ("1", "true", "t", "yes", "on"):
            return ""
        return _(
            "Velox is disabled on this database because it is a non-production "
            "(neutralized) copy. A copy inherits the gateway credentials it was "
            "restored with, so calling Velox from here could act on the live "
            "merchant account's stored cards. No request was sent. If this copy "
            "is intentionally connected to a Velox sandbox account, an "
            "administrator can set the system parameter "
            "'mh_payment.allow_velox_on_neutralized' to True to re-enable it."
        )

    def _velox_request(self, payload, operation_label=None, include_test_mode=True):
        """Send a POST request to Velox and return a normalized dict response.

        Velox returns URL-encoded response data for the transact.php API.
        This helper keeps low-level request/response handling in one place.
        """
        self.ensure_one()

        # Single chokepoint safety net: never talk to the live Velox gateway
        # from a neutralized (non-production) database. See
        # _velox_gateway_blocked_reason for why this matters.
        blocked_reason = self._velox_gateway_blocked_reason()
        if blocked_reason:
            label = (
                operation_label
                or (payload or {}).get("type")
                or (payload or {}).get("customer_vault")
                or "request"
            )
            _logger.warning(
                "Refusing Velox %s request on a neutralized database; no request was sent.",
                label,
            )
            raise UserError(blocked_reason)

        self._velox_ensure_configured()

        request_payload = dict(
            self._velox_prepare_common_payload(include_test_mode=include_test_mode),
            **(payload or {})
        )
        safe_payload = dict(request_payload)
        if safe_payload.get("security_key"):
            safe_payload["security_key"] = "***"

        label = operation_label or request_payload.get("type") or request_payload.get("customer_vault") or "request"
        _logger.info("Sending Velox %s request: %s", label, safe_payload)

        try:
            response = requests.post(
                self.velox_api_url,
                data=request_payload,
                timeout=45,
            )
            response.raise_for_status()
        except requests.RequestException as error:
            _logger.exception("Velox %s request failed", label)
            raise UserError(_("Velox request failed: %s") % error) from error

        parsed = self._velox_parse_response(response.text)
        _logger.info("Velox %s response: %s", label, self._velox_mask_response(parsed))
        return parsed

    def _velox_parse_response(self, response_text):
        parsed_qs = parse_qs(response_text or "", keep_blank_values=True)
        if parsed_qs:
            return {key: values[-1] if values else "" for key, values in parsed_qs.items()}

        # Fallback for unexpected plain text responses.
        return {
            "raw_response": response_text or "",
        }

    def _velox_mask_response(self, response):
        masked = dict(response or {})
        for key in ("cc_number", "card_number", "security_key"):
            if key in masked:
                masked[key] = "***"
        return masked

    def _velox_is_approved(self, response):
        return str((response or {}).get("response", "")).strip() == "1"

    def _velox_is_duplicate_response(self, response):
        """True when Velox refused the request as a duplicate transaction.

        Velox/NMI answers `Duplicate transaction REFID:<id>` when the amount and
        card match a request it already processed inside its duplicate window
        (20 minutes by default, longer if the merchant account is configured that
        way). It is a gateway-side rejection, not a card decline.
        """
        response = response or {}
        text = str(
            response.get("responsetext")
            or response.get("response_text")
            or response.get("raw_response")
            or ""
        ).lower()
        return "duplicate" in text

    def _velox_get_error_message(self, response):
        response = response or {}
        return (
            response.get("responsetext")
            or response.get("response_text")
            or response.get("message")
            or response.get("error")
            or response.get("raw_response")
            or _("Unknown Velox error")
        )

    def _velox_amount_to_string(self, amount):
        try:
            amount_decimal = Decimal(str(amount or "0")).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError):
            raise ValidationError(_("Invalid Velox amount: %s") % amount)
        return str(amount_decimal)

    def _velox_create_customer_vault(self, partner, collect_token):
        """Create a Velox Customer Vault record from a one-time Collect.js token."""
        self.ensure_one()
        if not collect_token:
            raise ValidationError(_("Missing Velox payment token."))

        partner_id = partner.id if partner else 0
        vault_id = "ODOO%s%s" % (partner_id, uuid4().hex[:18])

        payload = {
            "customer_vault": "add_customer",
            "customer_vault_id": vault_id,
            "payment_token": collect_token,
            "payment": "creditcard",
        }

        if partner:
            payload.update({
                "company": partner.commercial_company_name or "",
                "first_name": partner.name or "",
                "address1": partner.street or "",
                "address2": partner.street2 or "",
                "city": partner.city or "",
                "zip": partner.zip or "",
                "country": partner.country_id.code or "",
                "email": partner.email or "",
                "phone": partner.phone or getattr(partner, "mobile", False) or "",
            })
            if partner.state_id:
                payload["state"] = partner.state_id.code or partner.state_id.name or ""

        response = self._velox_request(
            payload,
            operation_label="customer_vault_add",
            include_test_mode=False,
        )
        if not self._velox_is_approved(response):
            raise UserError(_("Velox Customer Vault add failed: %s") % self._velox_get_error_message(response))

        # Velox may or may not echo the vault id. Since we supplied it, make sure
        # downstream Odoo code stores the known-good vault id, not a response/ref id.
        response["customer_vault_id"] = vault_id
        return response

    def _velox_delete_customer_vault(self, token):
        """Delete/archive a Velox Customer Vault card."""
        self.ensure_one()
        token.ensure_one()
        vault_id = token.provider_ref or token.velox_customer_vault_id
        if not vault_id:
            return {}

        payload = {
            "customer_vault": "delete_customer",
            "customer_vault_id": vault_id,
        }
        response = self._velox_request(
            payload,
            operation_label="customer_vault_delete",
            include_test_mode=False,
        )
        if not self._velox_is_approved(response):
            raise UserError(_("Velox Customer Vault delete failed: %s") % self._velox_get_error_message(response))
        return response

    def _velox_extract_vault_id(self, response):
        response = response or {}
        return (
            response.get("customer_vault_id")
            or response.get("customerid")
            or response.get("customer_id")
            or response.get("vault_id")
        )

    def _velox_extract_transaction_id(self, response):
        response = response or {}
        return (
            response.get("transactionid")
            or response.get("transaction_id")
            or response.get("transaction")
            or response.get("id")
        )

    def _velox_extract_card_details(self, response):
        """Extract non-sensitive card details from a Velox response when present."""
        response = response or {}
        card_number = (
            response.get("cc_number")
            or response.get("card_number")
            or response.get("account_number")
            or ""
        )
        digits = "".join(ch for ch in str(card_number) if ch.isdigit())
        last4 = digits[-4:] if len(digits) >= 4 else ""

        expiry = response.get("cc_exp") or response.get("ccexp") or response.get("expiration") or ""
        expiry_digits = "".join(ch for ch in str(expiry) if ch.isdigit())
        expiry_month = expiry_digits[:2] if len(expiry_digits) >= 2 else ""
        expiry_year = expiry_digits[2:] if len(expiry_digits) > 2 else ""

        return {
            "brand": response.get("cc_type") or response.get("card_type") or response.get("brand") or "",
            "last4": last4,
            "expiry_month": expiry_month,
            "expiry_year": expiry_year,
        }

    # === Verification ===========================================================

    def _velox_token_needs_verification(self, token):
        """Should this saved card be re-authorized before we accept an order?

        A card that already passed verification recently is trusted, which keeps
        repeat customers away from the processor's duplicate window entirely.
        """
        self.ensure_one()
        token.ensure_one()
        if token.velox_verification_state != "verified" or not token.velox_verified_at:
            return True
        days = self.velox_verification_reverify_days or 0
        if days <= 0:
            return True
        return token.velox_verified_at < fields.Datetime.now() - timedelta(days=days)

    def _velox_verification_amount_for_attempt(self, used_amounts=()):
        """Pick the verification amount, varying the cents to dodge duplicate checks."""
        self.ensure_one()
        base = Decimal(str(self.velox_verification_amount or 0.50)).quantize(Decimal("0.01"))
        if not self.velox_verification_amount_jitter:
            return base
        for _attempt in range(20):
            amount = (base + Decimal(random.randint(0, 49)) / Decimal(100)).quantize(Decimal("0.01"))
            if amount not in used_amounts:
                return amount
        return base

    def _velox_verify_token_with_auth_and_void(self, token, order_reference=None):
        """Run the EBMS-style temporary auth followed by an immediate void.

        Retries with a different amount when Velox answers with its
        duplicate-transaction check, and (by default) accepts a stubborn
        duplicate rather than blocking a customer at checkout.
        """
        self.ensure_one()
        token.ensure_one()

        base_reference = order_reference or "ODOO-CARD-VERIFY-%s" % token.id
        max_attempts = max(1, 1 + max(0, self.velox_verification_dup_retries or 0))
        used_amounts = set()
        auth_response = {}
        duplicate_seen = False

        for attempt in range(1, max_attempts + 1):
            amount = self._velox_verification_amount_for_attempt(used_amounts)
            used_amounts.add(amount)
            unique_reference = "%s-%s" % (base_reference, uuid4().hex[:10])
            auth_response = self._velox_authorize_vault_card(
                token,
                amount=amount,
                order_reference=unique_reference,
                dup_seconds=self.velox_verification_dup_seconds,
            )
            if self._velox_is_approved(auth_response):
                break
            if not self._velox_is_duplicate_response(auth_response):
                break
            duplicate_seen = True
            _logger.warning(
                "Velox verification of token %s rejected as a duplicate on attempt %s/%s "
                "(amount %s); retrying with a different amount.",
                token.id, attempt, max_attempts, amount,
            )

        auth_transaction_id = self._velox_extract_transaction_id(auth_response)

        if not self._velox_is_approved(auth_response):
            if duplicate_seen and self.velox_verification_dup_soft_pass:
                # Velox only answers "duplicate" when an identical authorization on
                # this same card was processed moments ago, so the card is live.
                # Accept it instead of turning a gateway race into a failed checkout.
                _logger.warning(
                    "Velox verification of token %s accepted on the duplicate-transaction response "
                    "after %s attempt(s): %s",
                    token.id, max_attempts, self._velox_get_error_message(auth_response),
                )
                token.write({
                    "velox_verification_state": "verified",
                    "velox_verified_at": fields.Datetime.now(),
                    "velox_verification_note": _(
                        "Accepted on the processor's duplicate-transaction answer — an identical "
                        "authorization on this card had just been processed, so no new "
                        "authorization was placed."
                    ),
                })
                return auth_response

            token.write({
                "velox_verification_state": "failed",
                "velox_verification_transaction_id": auth_transaction_id,
                "velox_verification_note": self._velox_get_error_message(auth_response),
            })
            raise UserError(_("Velox verification authorization failed: %s") % self._velox_get_error_message(auth_response))

        void_transaction_id = False
        if self.velox_auto_void_verification:
            void_response = self._velox_void_transaction(auth_transaction_id)
            void_transaction_id = self._velox_extract_transaction_id(void_response)
            if not self._velox_is_approved(void_response):
                token.write({
                    "velox_verification_state": "failed",
                    "velox_verification_transaction_id": auth_transaction_id,
                    "velox_verification_void_transaction_id": void_transaction_id,
                    "velox_verification_note": self._velox_get_error_message(void_response),
                })
                raise UserError(_(
                    "Velox verification authorization succeeded, but the automatic void failed. "
                    "Authorization transaction: %(transaction)s. Velox message: %(message)s",
                    transaction=auth_transaction_id,
                    message=self._velox_get_error_message(void_response),
                ))

        token.write({
            "velox_verification_state": "verified",
            "velox_verification_transaction_id": auth_transaction_id,
            "velox_verification_void_transaction_id": void_transaction_id,
            "velox_verified_at": fields.Datetime.now(),
            "velox_verification_note": False,
        })
        return auth_response

    def _velox_authorize_vault_card(self, token, amount=None, order_reference=None, dup_seconds=None):
        """Authorize a stored Velox Customer Vault card."""
        self.ensure_one()
        if not token:
            raise ValidationError(_("Missing payment token."))
        if not token.provider_ref:
            raise ValidationError(_("The selected payment token does not have a Velox vault reference."))

        amount = amount if amount is not None else self.velox_verification_amount
        payload = {
            "type": "auth",
            "customer_vault_id": token.provider_ref,
            "amount": self._velox_amount_to_string(amount),
            "payment": "creditcard",
        }
        if order_reference:
            payload["orderid"] = order_reference
        # dup_seconds=0 asks the gateway to skip duplicate checking, but only works
        # when "Allow Merchant Override" is enabled on the Velox/NMI account, so it
        # is opt-in. Otherwise only a positive window override is sent.
        if self.velox_verification_disable_dup_check:
            payload["dup_seconds"] = "0"
        elif dup_seconds is not None and int(dup_seconds) > 0:
            payload["dup_seconds"] = str(int(dup_seconds))

        return self._velox_request(payload, operation_label="auth")

    def _velox_sale_vault_card(self, token, amount, order_reference=None, description=None):
        """Charge a stored Velox Customer Vault card."""
        self.ensure_one()
        if not token:
            raise ValidationError(_("Missing payment token."))
        if not token.provider_ref:
            raise ValidationError(_("The selected payment token does not have a Velox vault reference."))

        payload = {
            "type": "sale",
            "customer_vault_id": token.provider_ref,
            "amount": self._velox_amount_to_string(amount),
            "payment": "creditcard",
        }
        if order_reference:
            payload["orderid"] = order_reference
        if description:
            payload["order_description"] = description

        return self._velox_request(payload, operation_label="sale")

    def _velox_void_transaction(self, transaction_id):
        """Void a Velox transaction by transaction ID."""
        self.ensure_one()
        if not transaction_id:
            raise ValidationError(_("Missing Velox transaction ID to void."))

        payload = {
            "type": "void",
            "transactionid": transaction_id,
        }
        return self._velox_request(payload, operation_label="void")
