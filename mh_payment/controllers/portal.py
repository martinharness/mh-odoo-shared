import logging
from urllib.parse import urlencode

from odoo import _, http
from odoo.exceptions import UserError, ValidationError
from odoo.http import request

_logger = logging.getLogger(__name__)


class VeloxCardPortal(http.Controller):

    @http.route("/my/payment_method", type="http", auth="user", website=True)
    def velox_payment_method_redirect(self, **kwargs):
        provider = request.env["payment.provider"].sudo().search([
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ], limit=1)
        if provider:
            return request.redirect("/my/velox/cards")
        return request.redirect("/my")

    def _sanitize_return_url(self, return_url):
        if return_url and return_url.startswith("/") and not return_url.startswith("//"):
            return return_url
        return ""

    def _get_partner(self):
        return request.env.user.partner_id.commercial_partner_id

    def _get_velox_provider(self):
        provider = request.env["payment.provider"].sudo().search([
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ], limit=1)
        if not provider:
            raise UserError(_("Velox payment provider is not enabled."))
        provider._velox_ensure_configured()
        return provider

    def _get_velox_tokens(self):
        partner = self._get_partner()
        return request.env["payment.token"].sudo().search([
            ("provider_id.code", "=", "velox"),
            ("partner_id", "=", partner.id),
            ("active", "=", True),
        ])

    @http.route("/my/velox/cards", type="http", auth="user", website=True)
    def velox_cards(self, **kwargs):
        tokens = self._get_velox_tokens()
        provider = request.env["payment.provider"].sudo().search([
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ], limit=1)

        return request.render("mh_payment.portal_velox_cards", {
            "tokens": tokens,
            "provider": provider,
            "target_partner": self._get_partner(),
            "success": kwargs.get("success"),
            "error": kwargs.get("error"),
        })

    @http.route("/my/velox/cards/add", type="http", auth="user", website=True, methods=["GET"])
    def velox_cards_add(self, **kwargs):
        try:
            provider = self._get_velox_provider()
        except Exception as error:
            return request.redirect("/my/velox/cards?%s" % urlencode({"error": str(error)}))

        return request.render("mh_payment.portal_velox_add_card", {
            "provider": provider,
            "target_partner": self._get_partner(),
            "error": kwargs.get("error"),
            "return_url": self._sanitize_return_url(kwargs.get("return_url")),
        })

    @http.route("/my/velox/cards/add", type="http", auth="user", website=True, methods=["POST"])
    def velox_cards_add_submit(self, **post):
        try:
            provider = self._get_velox_provider()
            partner = self._get_partner()

            collect_token = post.get("payment_token")
            if not collect_token:
                raise ValidationError(_("Velox did not return a payment token."))

            card_brand = post.get("card_brand") or ""
            card_last4 = post.get("card_last4") or ""
            expiry_month = post.get("expiry_month") or ""
            expiry_year = post.get("expiry_year") or ""

            vault_response = provider._velox_create_customer_vault(partner, collect_token)
            vault_id = provider._velox_extract_vault_id(vault_response)
            if not vault_id:
                raise UserError(_("Velox approved the request but did not return a Customer Vault ID."))

            # Prefer details returned by Velox if available, otherwise keep non-sensitive browser metadata.
            details = provider._velox_extract_card_details(vault_response)
            card_brand = details.get("brand") or card_brand or "Card"
            card_last4 = details.get("last4") or card_last4
            expiry_month = details.get("expiry_month") or expiry_month
            expiry_year = details.get("expiry_year") or expiry_year

            card_method = request.env.ref("payment.payment_method_card").sudo()
            token = request.env["payment.token"].sudo().create({
                "provider_id": provider.id,
                "payment_method_id": card_method.id,
                "partner_id": partner.id,
                "provider_ref": vault_id,
                "payment_details": card_last4 or vault_id,
                "velox_customer_vault_id": vault_id,
                "velox_card_brand": card_brand,
                "velox_card_last4": card_last4,
                "velox_expiry_month": expiry_month,
                "velox_expiry_year": expiry_year,
                "velox_billing_partner_id": partner.id,
            })

            try:
                provider._velox_verify_token_with_auth_and_void(token)
            except Exception:
                # Do not leave failed verification attempts visible as saved cards.
                _logger.exception("Velox card verification failed; cleaning up vault/token")
                try:
                    provider._velox_delete_customer_vault(token)
                except Exception:
                    _logger.exception("Unable to delete Velox vault record after failed verification")
                token.with_context(skip_velox_vault_delete=True).write({"active": False})
                raise

            return_url = self._sanitize_return_url(post.get("return_url"))
            if return_url:
                separator = "&" if "?" in return_url else "?"
                return request.redirect("%s%s%s" % (return_url, separator, urlencode({"velox_card_saved": "1"})))

            return request.redirect("/my/velox/cards?success=1")

        except Exception as error:
            _logger.exception("Unable to add Velox card")
            return request.redirect("/my/velox/cards/add?%s" % urlencode({"error": str(error)}))

    @http.route("/my/velox/cards/<int:token_id>/delete", type="http", auth="user", website=True, methods=["POST"])
    def velox_cards_delete(self, token_id, **post):
        try:
            partner = self._get_partner()
            token = request.env["payment.token"].sudo().search([
                ("id", "=", token_id),
                ("provider_id.code", "=", "velox"),
                ("partner_id", "=", partner.id),
                ("active", "=", True),
            ], limit=1)

            if not token:
                raise UserError(_("The selected Velox card was not found."))

            token.provider_id._velox_delete_customer_vault(token)
            token.with_context(skip_velox_vault_delete=True).write({"active": False})

            return request.redirect("/my/velox/cards?success=deleted")

        except Exception as error:
            _logger.exception("Unable to delete Velox card")
            return request.redirect("/my/velox/cards?%s" % urlencode({"error": str(error)}))
