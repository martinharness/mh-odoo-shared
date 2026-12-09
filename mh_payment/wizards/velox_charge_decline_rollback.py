"""A declined card leaves no invoice behind.

Pay & Process creates and posts the order's invoice BEFORE charging the card
(the accounting document has to exist for the payment to land on). When the
card was declined, the base wizard committed the failure note - and with it the
invoice it had just created and posted, so a declined order ended up invoiced.

This layer rolls the attempt back first - the invoice it created, or the
posting of a draft invoice - and only then records the failure on the order /
invoice / delivery, which the base wizard commits. The records are left as they
were before the button was pressed, plus the "Velox charge failed" note.

The deposit path (Down Payment) does not touch Accounting before the charge,
so the rollback there changes nothing.

Imported last in ``wizards/__init__.py`` so it wraps every other layer's
``_mark_charge_failed`` (the multi-invoice layer flags the rest of the batch
after this rollback, not before it).
"""

import logging

from odoo import models

_logger = logging.getLogger(__name__)


class VeloxChargeWizardDeclineRollback(models.TransientModel):
    _inherit = "mh.velox.charge.wizard"

    def _mark_charge_failed(self, message):
        self.ensure_one()
        # Undo everything this attempt did before the card was charged. The
        # wizard itself was saved by an earlier request, so it survives.
        self.env.cr.rollback()
        _logger.info(
            "mh_payment: Velox charge declined (wizard %s) - rolled back the "
            "accounting prepared for it", self.id)
        return super()._mark_charge_failed(message)
