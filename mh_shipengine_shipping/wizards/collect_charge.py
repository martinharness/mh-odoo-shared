"""Collect labels go on the order as a $0 shipping line.

Print Collect Label (Purolator, Loomis, UPS) bills the customer's own
courier account. It used to leave the order alone; now it applies the rate
like Apply & Print, but at $0 (no rate, no handling) and with "Collect"
after the service name, e.g. "Shipping - Loomis Ground Collect", on the
delivery's own SE line. The delivery's label shows the same name and a $0
customer charge.

Loaded last in wizards/__init__.py, so it sees the collect context the
courier files set before they call _print_label_from_rate.
"""

from odoo import models

from ..models.loomis_direct import LOOMIS_BILL_TO_CTX
from ..models.purolator_direct import PURO_BILL_TO_CTX
from ..models.ups_direct import UPS_BILL_TO_CTX

_COLLECT_KEYS = (PURO_BILL_TO_CTX, LOOMIS_BILL_TO_CTX, UPS_BILL_TO_CTX)
_SUFFIX = " Collect"


class MhShipEngineWizardCollect(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _mh_is_collect(self):
        return any(self.env.context.get(key) for key in _COLLECT_KEYS)

    def _rate_payload(self, rate):
        payload = super()._rate_payload(rate)
        if self._mh_is_collect():
            name = payload.get("service_name") or ""
            if not name.endswith(_SUFFIX):
                name = (name + _SUFFIX).strip()
            payload.update({
                "service_name": name,
                "service_type": name,
                "shipengine_amount": 0.0,
                "handling_charge": 0.0,
                "amount": 0.0,
            })
        return payload

    def _print_label_from_rate(self, rate, apply_to_order=False):
        if not (self._mh_is_collect() and self.picking_id):
            return super()._print_label_from_rate(rate, apply_to_order=apply_to_order)
        result = super()._print_label_from_rate(rate, apply_to_order=True)
        picking = self.picking_id
        if picking.mh_shipengine_label_id:
            vals = {"mh_shipengine_handling_charge": 0.0, "mh_shipengine_customer_charge": 0.0,
                    "mh_shipengine_charge_applied": True}
            name = picking.mh_shipengine_service_name or ""
            if name and not name.endswith(_SUFFIX):
                vals["mh_shipengine_service_name"] = name + _SUFFIX
            picking.write(vals)
        return result
