import logging
from urllib.parse import urlencode

from odoo import _, http
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import request

_logger = logging.getLogger(__name__)


class VeloxBackendCardController(http.Controller):

    def _check_backend_access(self):
        if not request.env.user.has_group("base.group_user"):
            raise AccessError(_("Only Odoo users can add cards from the backend."))

    def _get_partner(self, partner_id):
        self._check_backend_access()
        partner = request.env["res.partner"].sudo().browse(int(partner_id)).exists()
        if not partner:
            raise UserError(_("Customer was not found."))
        return partner.commercial_partner_id

    def _get_velox_provider(self):
        provider = request.env["payment.provider"].sudo().search([
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ], limit=1)
        if not provider:
            raise UserError(_("Velox payment provider is not enabled."))
        provider._velox_ensure_configured()
        return provider

    def _sanitize_return_url(self, return_url):
        if return_url and return_url.startswith("/") and not return_url.startswith("//"):
            return return_url
        return ""

    def _sanitize_source(self, source_model, source_id):
        if source_model not in ("sale.order", "stock.picking"):
            return "", 0
        try:
            source_id = int(source_id or 0)
        except (TypeError, ValueError):
            source_id = 0
        if not source_id:
            return "", 0
        return source_model, source_id

    def _return_to_partner_url(self, partner):
        return "/web#id=%s&model=res.partner&view_type=form" % partner.id

    def _apply_token_to_source(self, partner, token, source_model, source_id):
        source_model, source_id = self._sanitize_source(source_model, source_id)
        if not source_model or not source_id:
            return

        record = request.env[source_model].sudo().browse(source_id).exists()
        if not record:
            return

        sale_order = record if source_model == "sale.order" else record.sale_id
        if not sale_order:
            return

        if sale_order.partner_id.commercial_partner_id != partner:
            raise ValidationError(_(
                "The selected customer does not match the source document customer."
            ))

        sale_order.write({
            "mh_velox_payment_token_id": token.id,
            "mh_velox_charge_at_shipping": True,
            "mh_velox_verification_state": token.velox_verification_state,
            "mh_velox_verification_transaction_id": token.velox_verification_transaction_id,
            "mh_velox_verification_void_transaction_id": token.velox_verification_void_transaction_id,
        })

        sale_order.message_post(body=_(
            "Velox card added to customer file and selected for this order: %s",
            token._mh_velox_display_name(),
        ))

    @http.route(
        "/odoo/velox/cards/add/<int:partner_id>",
        type="http",
        auth="user",
        website=True,
        methods=["GET"],
    )
    def backend_add_card(self, partner_id, **kwargs):
        try:
            partner = self._get_partner(partner_id)
            provider = self._get_velox_provider()
        except Exception as error:
            return request.render("mh_payment.backend_velox_add_card_error", {
                "error": str(error),
            })

        source_model, source_id = self._sanitize_source(
            kwargs.get("source_model"),
            kwargs.get("source_id"),
        )
        return_url = (
            self._sanitize_return_url(kwargs.get("return_url"))
            or self._return_to_partner_url(partner)
        )

        return request.render("mh_payment.backend_velox_add_card", {
            "provider": provider,
            "target_partner": partner,
            "error": kwargs.get("error"),
            "success": kwargs.get("success"),
            "return_url": return_url,
            "source_model": source_model,
            "source_id": source_id,
        })

    @http.route(
        "/odoo/velox/cards/add/<int:partner_id>",
        type="http",
        auth="user",
        website=True,
        methods=["POST"],
    )
    def backend_add_card_submit(self, partner_id, **post):
        partner = False
        try:
            partner = self._get_partner(partner_id)
            provider = self._get_velox_provider()

            return_url = (
                self._sanitize_return_url(post.get("return_url"))
                or self._return_to_partner_url(partner)
            )
            source_model, source_id = self._sanitize_source(
                post.get("source_model"),
                post.get("source_id"),
            )

            collect_token = post.get("payment_token")
            if not collect_token:
                raise ValidationError(_("Velox did not return a payment token."))

            vault_response = provider._velox_create_customer_vault(partner, collect_token)
            vault_id = provider._velox_extract_vault_id(vault_response)
            if not vault_id:
                raise UserError(_("Velox approved the request but did not return a Customer Vault ID."))

            details = provider._velox_extract_card_details(vault_response)
            card_brand = details.get("brand") or post.get("card_brand") or "Card"
            card_last4 = details.get("last4") or post.get("card_last4") or ""
            expiry_month = details.get("expiry_month") or post.get("expiry_month") or ""
            expiry_year = details.get("expiry_year") or post.get("expiry_year") or ""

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
                _logger.exception("Backend Velox card verification failed; cleaning up vault/token")
                try:
                    provider._velox_delete_customer_vault(token)
                except Exception:
                    _logger.exception("Unable to delete Velox vault after failed backend verification")
                token.with_context(skip_velox_vault_delete=True).write({"active": False})
                raise

            self._apply_token_to_source(partner, token, source_model, source_id)

            partner.message_post(body=_(
                "Velox card added and verified: %s",
                token._mh_velox_display_name(),
            ))

            return request.redirect(return_url)

        except Exception as error:
            _logger.exception("Unable to add Velox card from backend")
            redirect_partner_id = partner.id if partner else partner_id

            params = {"error": str(error)}
            if post.get("return_url"):
                params["return_url"] = post.get("return_url")
            if post.get("source_model"):
                params["source_model"] = post.get("source_model")
            if post.get("source_id"):
                params["source_id"] = post.get("source_id")

            return request.redirect(
                "/odoo/velox/cards/add/%s?%s" % (
                    redirect_partner_id,
                    urlencode(params),
                )
            )
