"""Rate requests outside Canada, and the Rate Log.

1. INTERNATIONAL. Phones for addresses outside Canada / the USA are sent in
   E.123 form (+61 407 748 222), and a request from a sales order to another
   country carries one lump-sum customs line - the convention of the
   Commercial Invoice (Equine): HS 4201, harness & saddlery, made in Canada,
   at the order's goods value, duties paid by the consignee.

2. RATE LOG. Every rate lookup (one row per cart and request, duplicates from
   the parallel checkout calls folded together) records where it was going,
   what came back and how long it took - so "the customer saw no shipping
   options" can be looked up instead of guessed. Kept 90 days. The rows are
   written by shiptime_retired.py.
"""

import hashlib
import json
import logging
import re
import time
from datetime import timedelta

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.http import request

_logger = logging.getLogger(__name__)

_ORDER_CTX = "mh_shiptime_rate_order_id"
_CUSTOMS_CTX = "mh_shiptime_customs"  # {"value": float, "currency": "CAD" | "USD"}

LOG_DEDUPE_SECONDS = 120
LOG_KEEP_DAYS = 90

NORTH_AMERICA = ("CA", "US")
CUSTOMS_HS_CODE = "420100"
CUSTOMS_DESCRIPTION = "Harness, saddlery and leads"
CUSTOMS_ORIGIN = "CA"


def _e123(raw, calling_code):
    """'+<country code><number>' for ShipTime, or '' when it cannot be made.

    '0044 7578 719833' -> '+447578719833'; '(040) 774 8222' in Australia ->
    '+61407748222' (the national trunk 0 dropped); '+81 90-...' kept as typed
    digits. ShipTime's pattern allows 7 to 15 digits after the +.
    """
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    code = str(calling_code or "")
    if raw.startswith("+"):
        intl = digits
    elif digits.startswith("00"):
        intl = digits[2:]
    else:
        national = digits.lstrip("0")
        if code and national.startswith(code) and len(national) - len(code) >= 8:
            intl = national  # typed with the country code but without the +
        else:
            intl = code + national
    if 7 <= len(intl) <= 15:
        return "+" + intl
    return ""


def _request_source():
    try:
        path = request.httprequest.path or ""
    except Exception:  # noqa: BLE001 - no HTTP request (cron, shell)
        return "other"
    return "backend" if path.startswith("/web/") else "website"


class MhShiptimeRateLog(models.Model):
    _name = "mh.shiptime.rate.log"
    _description = "Rate Log"
    _order = "id desc"
    _rec_name = "destination"

    order_id = fields.Many2one("sale.order", string="Order", ondelete="set null", index=True)
    partner_id = fields.Many2one(related="order_id.partner_id", string="Customer")
    source = fields.Selection(
        [("website", "Website checkout"), ("backend", "Back office"), ("other", "Other")],
        default="other",
    )
    outcome = fields.Selection(
        [("ok", "Rates returned"), ("empty", "No rates"), ("error", "Error")],
        required=True,
        index=True,
    )
    retried = fields.Boolean(help="The first attempt failed or came back empty and was asked again.")
    first_problem = fields.Text(help="What went wrong on the first attempt, when it was retried.")
    duration = fields.Float(string="Seconds", digits=(6, 1))
    destination = fields.Char()
    country_code = fields.Char(string="Country")
    quote_count = fields.Integer(string="Rates")
    services = fields.Text(string="Rates Returned")
    messages = fields.Text(string="Messages")
    error = fields.Text()
    request_json = fields.Text(string="Request", help="Kept for lookups that did not return rates.")
    request_key = fields.Char(index=True)

    @api.autovacuum
    def _gc_old_rate_logs(self):
        self.search([("create_date", "<", fields.Datetime.now() - timedelta(days=LOG_KEEP_DAYS))]).unlink()


class ResCompany(models.Model):
    _inherit = "res.company"

    # ------------------------------------------------------------------
    # international: phone and customs
    # ------------------------------------------------------------------
    def _mh_shiptime_address(self, partner):
        address = super()._mh_shiptime_address(partner)
        country = (address.get("countryCode") or "").upper()
        if not country or country in NORTH_AMERICA:
            return address
        candidates = []
        if partner:
            candidates.append(partner.phone)
            if "mobile" in partner._fields:
                candidates.append(partner.mobile)
            if partner.parent_id:
                candidates.append(partner.parent_id.phone)
        calling = partner.country_id.phone_code if partner and partner.country_id else False
        phone = ""
        for raw in candidates:
            phone = _e123(raw, calling)
            if phone:
                break
        if not phone:
            company_partner = self.partner_id
            phone = _e123(company_partner.phone, company_partner.country_id.phone_code or 1)
        if phone:
            address["phone"] = phone
        return address

    def _mh_shiptime_rate_request(self, ship_from, ship_to, packages):
        rate_request = super()._mh_shiptime_rate_request(ship_from, ship_to, packages)
        customs = self.env.context.get(_CUSTOMS_CTX)
        origin = ((rate_request.get("from") or {}).get("countryCode") or "").upper()
        destination = ((rate_request.get("to") or {}).get("countryCode") or "").upper()
        if customs and origin and destination and origin != destination and "customsInvoice" not in rate_request:
            rate_request["customsInvoice"] = self._mh_shiptime_lump_sum_customs(rate_request, customs)
        return rate_request

    def _mh_shiptime_lump_sum_customs(self, rate_request, customs):
        to = rate_request.get("to") or {}
        weight = round(sum(float(item.get("weight") or 0.0) for item in rate_request.get("lineItems") or []), 3)
        currency = customs.get("currency") if customs.get("currency") in ("CAD", "USD") else "CAD"
        contact = {
            key: to.get(key) or ""
            for key in ("attention", "city", "companyName", "countryCode", "phone", "postalCode", "state", "streetAddress")
        }
        for key in ("streetAddress2", "email"):
            if to.get(key):
                contact[key] = to[key]
        contact["residential"] = bool(to.get("residential"))
        return {
            "currency": currency,
            "reasonForExport": "COMMERCIAL",
            "dutiesAndTaxes": {"dutiable": True, "paidBy": "CONSIGNEE"},
            "invoiceContact": contact,
            "invoiceItems": [{
                "code": CUSTOMS_HS_CODE,
                "description": CUSTOMS_DESCRIPTION,
                "origin": CUSTOMS_ORIGIN,
                "quantity": 1,
                # cents; ShipTime wants a real value, so never 0
                "unitPrice": max(int(round(float(customs.get("value") or 0.0) * 100)), 100),
                "weight": weight or 0.1,
            }],
        }

    # ------------------------------------------------------------------
    # rate log
    # ------------------------------------------------------------------
    def _mh_shiptime_log_rates(self, rate_request, outcome, started, quotes=None, messages=None,
                               error=False, first_problem=False):
        """Write one rate-log row on its own cursor, so it survives a rollback
        of the checkout request and never blocks it. Never raises."""
        try:
            to = rate_request.get("to") or {}
            body = json.dumps(rate_request, sort_keys=True)
            key = hashlib.sha256(body.encode()).hexdigest()[:32]
            destination = " ".join(
                part for part in (to.get("city"), to.get("state"), to.get("postalCode"), to.get("countryCode")) if part
            )
            services = "\n".join(
                "%s - %s: %.2f" % (q.get("carrier_code") or "", q.get("service_name") or q.get("service_code") or "",
                                   float(q.get("amount") or 0.0))
                for q in sorted(quotes or [], key=lambda q: float(q.get("amount") or 0.0))
            )
            vals = {
                "order_id": self.env.context.get(_ORDER_CTX) or False,
                "source": _request_source(),
                "outcome": outcome,
                "retried": bool(first_problem),
                "first_problem": first_problem or False,
                "duration": round(time.time() - started, 1),
                "destination": destination,
                "country_code": (to.get("countryCode") or "").upper(),
                "quote_count": len(quotes or []),
                "services": services or False,
                "messages": "\n".join(str(m) for m in (messages or [])) or False,
                "error": (error or "")[:4000] or False,
                "request_json": body if outcome != "ok" else False,
                "request_key": key,
            }
            with self.env.registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                Log = env["mh.shiptime.rate.log"]
                if vals["order_id"] and not env["sale.order"].browse(vals["order_id"]).exists():
                    vals["order_id"] = False
                cutoff = fields.Datetime.now() - timedelta(seconds=LOG_DEDUPE_SECONDS)
                if Log.search_count([
                    ("request_key", "=", key),
                    ("outcome", "=", outcome),
                    ("create_date", ">=", cutoff),
                ]):
                    return
                Log.create(vals)
        except Exception:  # noqa: BLE001
            _logger.exception("Could not write the rate log")


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _mh_shiptime_customs(self):
        """Lump-sum customs value of the goods on the order (shipping and
        service lines left out), in CAD or USD as ShipTime requires."""
        self.ensure_one()
        lines = self.order_line.filtered(
            lambda line: not line.display_type
            and not line.is_delivery
            and not (line.product_id and line.product_id.type == "service")
        )
        value = sum(lines.mapped("price_subtotal"))
        currency = self.currency_id
        if currency.name in ("CAD", "USD"):
            return {"value": value, "currency": currency.name}
        cad = self.env.ref("base.CAD", raise_if_not_found=False) or self.company_id.currency_id
        value = currency._convert(value, cad, self.company_id, fields.Date.context_today(self))
        return {"value": value, "currency": cad.name}


class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    def mh_shipengine_rate_shipment(self, order):
        ctx = {_ORDER_CTX: order.id}
        try:
            ctx[_CUSTOMS_CTX] = order.sudo()._mh_shiptime_customs()
        except Exception:  # noqa: BLE001 - never block a domestic rate over customs
            _logger.exception("Could not work out the customs value for %s", order.display_name)
        return super().mh_shipengine_rate_shipment(order.with_context(**ctx))
