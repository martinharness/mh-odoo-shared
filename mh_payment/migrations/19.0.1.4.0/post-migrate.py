import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Seed the e-Transfer email and PayPal.Me handle on existing installs.

    post_init_hook only runs on a fresh install, so an already-installed
    database needs this migration to populate the new provider fields. Only
    empty values are filled, so administrator edits are preserved.
    """
    env = api.Environment(cr, SUPERUSER_ID, {})
    Provider = env["payment.provider"].sudo()

    etransfer = env.ref(
        "mh_payment.payment_provider_interac_etransfer", raise_if_not_found=False
    )
    if etransfer and not etransfer.mh_etransfer_email:
        etransfer.mh_etransfer_email = "accounting@example.com"
        _logger.info("mh_payment: seeded e-Transfer recipient email on provider %s.", etransfer.id)

    paypal = Provider.search(
        [("code", "=", "custom"), ("name", "ilike", "paypal")], limit=1
    )
    if paypal and not paypal.mh_paypal_me_username:
        paypal.mh_paypal_me_username = "your-paypal-me-handle"
        _logger.info("mh_payment: seeded PayPal.Me username on provider %s.", paypal.id)
