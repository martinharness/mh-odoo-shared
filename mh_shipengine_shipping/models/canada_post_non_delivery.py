"""Canada Post non-delivery handling per service (US / international labels).

models/canada_post_direct.py labels every parcel leaving Canada with RASE
(return at sender's expense). Canada Post only accepts some codes per
service, and a wrong one fails the label with error 8716 "This product
requires a valid value for Non-Delivery Handling". Get Service
(rating/v1/services/<code>) lists them, e.g. on production:

* USA.TP, INT.TP, USA.SP.AIR, INT.SP.*: RTS (return to sender)
* USA.EP, USA.XP, INT.XP, INT.IP.*: RASE or ABAN
* USA.PW.*, INT.PW.*: none

The label asks Get Service once per service (kept in memory) and sends
RASE when allowed, else RTS, else ABAN, else no non-delivery option.
"""

import logging

from odoo import models
from odoo.exceptions import UserError

from .canada_post_direct import CP_RATING

_logger = logging.getLogger(__name__)

_CP_SERVICE_OPTIONS = {}  # service code -> option codes Canada Post allows
_NON_DELIVERY = ("RASE", "RTS", "ABAN")


class ResCompanyCanadaPostNonDelivery(models.Model):
    _inherit = "res.company"

    def _mh_cp_non_delivery(self, service_code):
        codes = _CP_SERVICE_OPTIONS.get(service_code)
        if codes is None:
            try:
                response = self._mh_cp_call("GET", "%s/services/%s" % (CP_RATING, service_code), timeout=20)
                if response.status_code == 200:
                    data = self._mh_cp_json(response)
                    codes = [str(o.get("optionCode") or "") for o in (data.get("options") or [])
                             if isinstance(o, dict)]
                    _CP_SERVICE_OPTIONS[service_code] = codes
                else:
                    _logger.warning("Canada Post Get Service %s: HTTP %s", service_code, response.status_code)
            except UserError as exc:
                _logger.warning("Canada Post Get Service %s: %s", service_code, exc)
        if codes is None:
            # Canada Post did not answer: its published rules.
            if ".PW." in service_code:
                return ""
            return "RTS" if service_code.endswith(".TP") or ".SP." in service_code else "RASE"
        return next((code for code in _NON_DELIVERY if code in codes), "")

    def _mh_cp_shipment_payload(self, rate_request, service_code, parcel, day, ref1="", ref2=""):
        payload = super()._mh_cp_shipment_payload(rate_request, service_code, parcel, day, ref1=ref1, ref2=ref2)
        spec = payload.get("deliverySpec") or {}
        if not service_code.startswith("DOM."):
            options = [o for o in (spec.get("options") or []) if o.get("optionCode") not in _NON_DELIVERY]
            code = self._mh_cp_non_delivery(service_code)
            if code:
                options.append({"optionCode": code})
            if options:
                spec["options"] = options
            else:
                spec.pop("options", None)
        return payload
