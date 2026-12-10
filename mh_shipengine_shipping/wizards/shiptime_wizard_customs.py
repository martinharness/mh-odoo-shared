"""The rate-shop / label wizard sends the same lump-sum customs line as the
website (models/shiptime_resilience.py) when the delivery leaves Canada, so
international shipments can be rated - and labelled - at all. The value is
the sales order's goods; the order also tags the rate log row."""

import logging

from odoo import models

from ..models.shiptime_resilience import _CUSTOMS_CTX, _ORDER_CTX

_logger = logging.getLogger(__name__)


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _mh_shiptime_rate_context(self):
        self.ensure_one()
        ctx = {}
        order = self.sale_order_id
        if order:
            ctx[_ORDER_CTX] = order.id
            try:
                ctx[_CUSTOMS_CTX] = order.sudo()._mh_shiptime_customs()
            except Exception:  # noqa: BLE001
                _logger.exception("Could not work out the customs value for %s", order.display_name)
        return ctx

    def _build_rate_request(self):
        self.ensure_one()
        return super(
            MhShipEngineWizard, self.with_context(**self._mh_shiptime_rate_context())
        )._build_rate_request()
