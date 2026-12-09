import logging

from odoo import _
from odoo.http import request

from odoo.addons.account_payment.controllers.portal import PortalAccount

_logger = logging.getLogger(__name__)


class VeloxInvoicePortal(PortalAccount):

    def _mh_velox_invoice_provider(self, company):
        """Return the Velox provider to force on portal invoice payments, if usable."""
        domain = [
            ("code", "=", "velox"),
            ("state", "!=", "disabled"),
        ]
        if company:
            domain.append(("company_id", "=", company.id))

        provider = request.env["payment.provider"].sudo().search(domain, limit=1)
        if not provider:
            provider = request.env["payment.provider"].sudo().search([
                ("code", "=", "velox"),
                ("state", "!=", "disabled"),
            ], limit=1)

        if provider:
            try:
                provider._velox_ensure_configured()
            except Exception:
                _logger.exception("Velox is enabled but not configured for portal invoice payment")
                return request.env["payment.provider"]
        return provider

    def _get_common_page_view_values(self, invoices_data, access_token=None, **kwargs):
        values = super()._get_common_page_view_values(
            invoices_data, access_token=access_token, **kwargs
        )

        provider = self._mh_velox_invoice_provider(invoices_data.get("company"))
        values["mh_velox_portal_invoice_pay"] = bool(provider)
        if not provider:
            # Velox is unavailable/misconfigured: keep Odoo's default behavior so
            # customers are not locked out of paying entirely.
            return values

        is_public = request.env.user._is_public()
        currency = invoices_data["currency"]
        availability_report = {}

        if is_public:
            # Public share-link (emailed invoice): no login, so no saved cards -
            # offer a new card only. Full residual is charged via Velox on submit.
            payment_methods = request.env.ref("payment.payment_method_card").sudo()
            tokens = request.env["payment.token"].sudo()
        else:
            partner_sudo = request.env.user.partner_id
            payment_methods = request.env["payment.method"].sudo()._get_compatible_payment_methods(
                provider.ids,
                partner_sudo.id,
                currency_id=currency.id,
                report=availability_report,
            ).filtered(lambda payment_method: payment_method.code == "card")
            if not payment_methods:
                payment_methods = request.env.ref("payment.payment_method_card").sudo()

            tokens = request.env["payment.token"].sudo().search([
                ("provider_id", "=", provider.id),
                ("partner_id", "child_of", partner_sudo.commercial_partner_id.id),
                ("active", "=", True),
            ])

        values.update({
            "providers_sudo": provider,
            "payment_methods_sudo": payment_methods[:1],
            "tokens_sudo": tokens,
            "availability_report": availability_report,
            "show_tokenize_input_mapping": {provider.id: False},
            "submit_button_label": _("Pay by Credit Card"),
        })
        return values
