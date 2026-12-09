import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def _get_env(env_or_cr, registry=None):
    if registry is None:
        return env_or_cr
    return api.Environment(env_or_cr, SUPERUSER_ID, {})


def _seed_quote_email_defaults(env):
    """Seed the e-Transfer email and PayPal.Me handle used by quotation emails.

    Only fills empty values, so an administrator's later edits on the provider
    form are never overwritten. The e-Transfer provider is found by its stable
    external id; the PayPal provider was created by hand and is matched by name.
    """
    Provider = env["payment.provider"].sudo()

    etransfer = env.ref(
        "mh_payment.payment_provider_interac_etransfer", raise_if_not_found=False
    )
    if etransfer and not etransfer.mh_etransfer_email:
        etransfer.mh_etransfer_email = "accounting@example.com"

    paypal = Provider.search(
        [("code", "=", "custom"), ("name", "ilike", "paypal")], limit=1
    )
    if paypal and not paypal.mh_paypal_me_username:
        paypal.mh_paypal_me_username = "your-paypal-me-handle"


def post_init_hook(env_or_cr, registry=None):
    """Remove or hide duplicate Velox providers left from module consolidation."""
    env = _get_env(env_or_cr, registry)

    _seed_quote_email_defaults(env)

    Provider = env["payment.provider"].sudo().with_context(active_test=False)
    providers = Provider.search([("code", "=", "velox")], order="id")
    if len(providers) <= 1:
        return

    current_ref = env.ref("mh_payment.payment_provider_velox", raise_if_not_found=False)
    configured = providers.filtered(
        lambda provider: provider.state != "disabled"
        or bool(provider.velox_private_api_key)
        or bool(provider.velox_public_tokenization_key)
    )
    keep = configured[:1] or (current_ref if current_ref in providers else providers[:1])

    model_data = env["ir.model.data"].sudo().search([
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
