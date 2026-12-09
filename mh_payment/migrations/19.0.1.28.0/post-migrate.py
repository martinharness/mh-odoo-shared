"""19.0.1.28.0

1. Turn the Credit Card terms guard on for the existing Credit Card term(s).
2. Backfill the card used onto past backend Velox charges. Those payments were
   registered with a memo of "Velox <transaction id>" and no card; the charged
   invoice / order still carries the transaction id and the token, so the card
   summary can be recovered and stamped on ``amh_card_display``.
"""

import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {"active_test": False})

    terms = env["account.payment.term"].search([("name", "ilike", "credit card")])
    if terms:
        terms.write({"mh_card_charge_required": True})
        _logger.info("mh_payment: Charge Card Before Invoicing set on %s", terms.mapped("name"))

    Payment = env["account.payment"]
    if "amh_card_display" not in Payment._fields:
        return

    payments = Payment.search([
        ("amh_card_display", "=", False),
        ("memo", "=like", "Velox %"),
    ])
    filled = 0
    for payment in payments:
        transaction_id = (payment.memo or "")[len("Velox "):].strip()
        if not transaction_id:
            continue
        token = env["account.move"].search([
            ("mh_velox_charge_transaction_id", "=", transaction_id),
            ("mh_velox_payment_token_id", "!=", False),
        ], limit=1).mh_velox_payment_token_id
        if not token:
            token = env["sale.order"].search([
                ("mh_velox_charge_transaction_id", "=", transaction_id),
                ("mh_velox_payment_token_id", "!=", False),
            ], limit=1).mh_velox_payment_token_id
        if not token:
            continue
        summary = token._mh_velox_card_summary()
        if summary:
            payment.amh_card_display = summary
            filled += 1
    _logger.info("mh_payment: card backfilled on %s of %s Velox payments", filled, len(payments))
