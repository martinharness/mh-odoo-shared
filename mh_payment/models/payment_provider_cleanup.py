import logging

from odoo import api, models

_logger = logging.getLogger(__name__)


class PaymentProvider(models.Model):
    _inherit = "payment.provider"

    @api.model
    def _mh_payment_cleanup_duplicate_velox_providers(self):
        providers = self.sudo().with_context(active_test=False).search(
            [("code", "=", "velox")],
            order="id",
        )
        if len(providers) <= 1:
            return True

        current_ref = self.env.ref("mh_payment.payment_provider_velox", raise_if_not_found=False)
        configured = providers.filtered(
            lambda provider: provider.state != "disabled"
            or bool(provider.velox_private_api_key)
            or bool(provider.velox_public_tokenization_key)
        )
        keep = configured[:1] or (current_ref if current_ref in providers else providers[:1])

        model_data = self.env["ir.model.data"].sudo().search([
            ("module", "=", "mh_payment"),
            ("name", "=", "payment_provider_velox"),
            ("model", "=", "payment.provider"),
        ], limit=1)
        if model_data and model_data.res_id != keep.id:
            model_data.write({"res_id": keep.id})

        for provider in providers - keep:
            try:
                provider.unlink()
            except Exception:
                _logger.info(
                    "Unable to delete duplicate Velox provider %s during mh_payment cleanup; disabling it instead.",
                    provider.id,
                    exc_info=True,
                )
                values = {}
                if "state" in provider._fields:
                    values["state"] = "disabled"
                if "is_published" in provider._fields:
                    values["is_published"] = False
                if "active" in provider._fields:
                    values["active"] = False
                if values:
                    provider.write(values)
        return True
