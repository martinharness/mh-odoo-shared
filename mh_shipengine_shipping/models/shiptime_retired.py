"""ShipTime retired: rates come straight from the couriers, all at once.

Purolator, Canada Post, Loomis and UPS all run on their own direct
connections, so ShipTime is no longer used for anything:

* Rating asks every direct courier at the same time (one thread each) instead
  of one after the other, so a rate shop takes as long as the slowest courier
  (under a second) rather than the sum of all of them. Purolator and Loomis
  rate Canadian shipments only; Canada Post and UPS rate Canada, the USA and
  international; DHL Express the USA and international only. One courier
  failing never hides the others.
* The same request asked again within two minutes (website checkout rates
  every delivery method with the same cart) is answered from memory, and
  workers asking for the same cart at the same moment share one lookup.
* Every lookup still lands in the Rate Log (Inventory > Configuration).
* Website checkout: the order's saved shipping choice is rewritten from the
  delivery method the customer actually picked (_create_delivery_line), so
  the shipper sees what was paid for (e.g. paid Loomis Ground, saved
  Expedited Parcel).

Loaded last, so this sits above every other rating override.
"""

import json
import logging
import threading
import time

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

RATE_CACHE_TTL = 120
RATE_CACHE_MAX = 300
_RATE_CACHE = {}  # key -> (time, (quotes, messages))
_RATE_LOCKS = {}
_LOCKS_GUARD = threading.Lock()

# (label, "is it on Direct" method, quotes method, where it rates:
#  "canada" = inside Canada only, "abroad" = USA / international only, "all")
_COURIERS = (
    ("Purolator", "_mh_puro_direct_active", "_mh_puro_direct_quotes", "canada"),
    ("Canada Post", "_mh_cp_direct_active", "_mh_cp_direct_quotes", "all"),
    ("Loomis", "_mh_loomis_direct_active", "_mh_loomis_direct_quotes", "canada"),
    ("UPS", "_mh_ups_direct_active", "_mh_ups_direct_quotes", "all"),
    ("DHL Express", "_mh_dhl_direct_active", "_mh_dhl_direct_quotes", "abroad"),
)


def _key_lock(key):
    with _LOCKS_GUARD:
        if len(_RATE_LOCKS) > RATE_CACHE_MAX:
            _RATE_LOCKS.clear()
        return _RATE_LOCKS.setdefault(key, threading.Lock())


class ResCompanyShipTimeRetired(models.Model):
    _inherit = "res.company"

    # ------------------------------------------------------------------
    # rating: every direct courier at the same time
    # ------------------------------------------------------------------
    def _mh_rate_jobs(self, rate_request):
        self.ensure_one()
        origin = ((rate_request.get("from") or {}).get("countryCode") or "CA").upper()
        destination = ((rate_request.get("to") or {}).get("countryCode") or "").upper()
        jobs = []
        if origin != "CA" or not destination:
            return jobs
        for label, active, method, scope in _COURIERS:
            if (scope == "canada" and destination != "CA") or (scope == "abroad" and destination == "CA"):
                continue
            check = getattr(self, active, None)
            try:
                if check and check() and hasattr(self, method):
                    jobs.append((label, method))
            except Exception:  # noqa: BLE001 - a broken setting just leaves that courier out
                _logger.exception("Could not check whether %s is on Direct", label)
        return jobs

    def _mh_rate_one_courier(self, label, method, rate_request, results, index):
        """Runs in its own thread with its own database cursor."""
        try:
            with self.env.registry.cursor() as cr:
                env = api.Environment(cr, self.env.uid, dict(self.env.context))
                company = env["res.company"].browse(self.id)
                quotes, messages = getattr(company, method)(rate_request)
                results[index] = (list(quotes or []), list(messages or []))
        except UserError as exc:
            results[index] = ([], [str(exc)])
        except Exception as exc:  # noqa: BLE001 - never lose the other couriers over one
            _logger.exception("%s direct rating failed", label)
            results[index] = ([], ["%s: %s" % (label, exc)])

    def _mh_rate_all_couriers(self, rate_request):
        jobs = self._mh_rate_jobs(rate_request)
        if not jobs:
            return [], [_("No courier is set to Direct for this shipment (Company > Courier Connections).")]
        results = [None] * len(jobs)
        if len(jobs) == 1:
            self._mh_rate_one_courier(jobs[0][0], jobs[0][1], rate_request, results, 0)
        else:
            threads = [
                threading.Thread(
                    target=self._mh_rate_one_courier,
                    args=(label, method, rate_request, results, index),
                    name="mh-rate-%s" % label,
                    daemon=True,
                )
                for index, (label, method) in enumerate(jobs)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(75)
        quotes, messages = [], []
        for (label, _method), result in zip(jobs, results):
            if result is None:
                messages.append(_("%s did not answer in time.") % label)
                continue
            quotes += result[0]
            messages += result[1]
        return quotes, messages

    def _mh_shiptime_get_quotes(self, rate_request):
        self.ensure_one()
        body = json.dumps(rate_request, sort_keys=True, default=str)
        key = (self.id, body, json.dumps(self.env.context.get("mh_shiptime_customs") or {}, sort_keys=True, default=str))
        cached = _RATE_CACHE.get(key)
        if cached and time.time() - cached[0] < RATE_CACHE_TTL:
            return cached[1]
        with _key_lock(key):
            cached = _RATE_CACHE.get(key)
            if cached and time.time() - cached[0] < RATE_CACHE_TTL:
                return cached[1]
            started = time.time()
            quotes, messages = self._mh_rate_all_couriers(rate_request)
            result = (quotes, messages)
            if quotes:
                if len(_RATE_CACHE) > RATE_CACHE_MAX:
                    _RATE_CACHE.clear()
                _RATE_CACHE[key] = (time.time(), result)
            log = getattr(self, "_mh_shiptime_log_rates", None)
            if log:
                log(rate_request, "ok" if quotes else "empty", started, quotes=quotes, messages=messages)
            return result

    def _mh_shiptime_all_quotes(self, rate_request):
        """The no-rate list reads the quotes Get Rates just fetched."""
        body = json.dumps(rate_request, sort_keys=True, default=str)
        now = time.time()
        for (company_id, cached_body, _customs), (stamp, result) in list(_RATE_CACHE.items()):
            if company_id == self.id and cached_body == body and now - stamp < RATE_CACHE_TTL:
                return result
        return self._mh_shiptime_get_quotes(rate_request)


class SaleOrderCheckoutChoice(models.Model):
    _inherit = "sale.order"

    def _mh_record_checkout_choice(self, carrier, amount):
        for order in self:
            if not carrier or carrier.delivery_type != "mh_shipengine":
                continue
            service = carrier.mh_shipengine_service_id
            if not service:
                continue
            handling = service.website_handling_charge or 0.0
            order.sudo().write({
                "mh_shipengine_selected_rate_id": False,
                "mh_shipengine_selected_carrier_code": service.carrier_code or False,
                "mh_shipengine_selected_carrier_id": service.carrier_id.shipengine_carrier_id or False,
                "mh_shipengine_selected_service_code": service.service_code or False,
                "mh_shipengine_selected_service_name": service.name or False,
                "mh_shipengine_selected_shipengine_amount": max((amount or 0.0) - handling, 0.0),
                "mh_shipengine_handling_charge": handling,
                "mh_shipengine_selected_amount": amount or 0.0,
                "mh_shipengine_selected_rated_at": fields.Datetime.now(),
            })

    def _create_delivery_line(self, carrier, price_unit, *args, **kwargs):
        # Every way a delivery method lands on an order (website checkout, the
        # backend "Add shipping" dialog) creates its line here.
        line = super()._create_delivery_line(carrier, price_unit, *args, **kwargs)
        self._mh_record_checkout_choice(carrier, price_unit)
        return line
