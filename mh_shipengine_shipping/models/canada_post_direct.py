"""Canada Post straight from Canada Post (new Developer Portal, REST + JSON).

Canada Post retired the old XML / username-password gateway (soa-gw) on
2026-04-30. The Developer Portal apps (developer-developpeur.canadapost-
postescanada.ca) use OAuth 2.0 client credentials: the app's key and secret
get a Bearer token (scope "merchant"), and every call is JSON at
https://api.canadapost-postescanada.ca/prod/devportal-portaildesdeveloppeurs.
A "Test" app returns stubbed data and never bills; a "Production" app bills.
The host is the same for both - the app type decides.

When Canada Post's "Connect via" is Direct (models/direct_couriers.py), for a
shipment from Canada (domestic, US or international):

* Rates: every rate lookup (rate shop and website checkout both go through
  _mh_shiptime_get_quotes) drops ShipTime's Canada Post quotes and adds
  Canada Post's own prices (Rating, POST /rating/v1/prices). Several boxes are
  rated box by box and summed per service.
* Labels: a Canada Post rate printed from the rate shop is bought from Canada
  Post (Shipping, POST /shipping/v1/{customer}/{customer}/shipments, one per
  box) in a daily group, with a 4x6 PDF label. The delivery keeps it as
  'CP-<shipment id>[,<id>...]'.
* Void: a shipment not yet on a manifest is deleted at Canada Post; one that
  is already manifested gets a refund request.
* Manifest: Canada Post bills shipments when they are transmitted on a
  manifest. Every weekday after the company's cut-off time (default 4:45 pm)
  a scheduled action transmits the day's group, stores the manifest PDF under
  Inventory > Configuration > Canada Post Manifests, and marks the shipments.
  "Transmit Manifest Now" on the Courier Connections tab does it at once.
  Shipments Canada Post has in a group but Odoo does not know about (a label
  whose save rolled back) are left off the manifest, so they are never billed.

Canada Post's published OpenAPI documents the request bodies but not every
response, so responses are read tolerantly (camelCase or kebab-case keys,
links found wherever they sit) and failures show Canada Post's raw answer.

Each direct quote reuses the ShipTime Canada Post service with the same
service code (DOM.EP, DOM.PC, ...), so Allowed Rate Shop / Website ticks and
handling charges keep working. US and international shipments are direct
too: rated to the ZIP / country, labelled with the RASE non-delivery option and
one lump-sum customs line (HS 4201, made in Canada, the order's goods value in
CAD), and manifested with the rest.

The label hooks are wired in from wizards/canada_post_direct_wizard.py, which
loads after wizards/shiptime_quote_ship.py (that file replaces the ShipTime
label purchase without calling super).
"""

import base64
import json
import logging
import re
import time
from datetime import datetime, timedelta

import pytz
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.pdf import merge_pdf

from .direct_couriers import _notify, _short

_logger = logging.getLogger(__name__)

CP_API = "https://api.canadapost-postescanada.ca/prod/devportal-portaildesdeveloppeurs"
CP_TOKEN_URL = CP_API + "/cpc-api-native-oauth-provider/oauth2/token"
CP_RATING = CP_API + "/rating/v1"
CP_SHIPPING = CP_API + "/shipping/v1"

CP_DIRECT_RATE_PREFIX = "cp-direct:"
CP_SERVICE_CTX = "mh_cp_service_code"
CP_TZ = "America/Toronto"
_KG_PER_LB = 0.45359237
_CM_PER_IN = 2.54
_CP_TOKENS = {}  # (company id, key) -> (token, expires at)
_CP_CACHE = {}
_CP_CACHE_TTL = 300
_CP_CACHE_MAX = 200
_CP_LABELS = {}  # shipment key -> label PDF, between buying and storing it


def _postal(value):
    return re.sub(r"\s+", "", (value or "").upper())


def _clip(value, length):
    return (value or "").strip()[:length]


def _phone(value):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return "%s-%s-%s" % (digits[:3], digits[3:6], digits[6:])
    return _clip(value, 25) or "555-555-0100"


def _norm(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _find(data, *names):
    """First value anywhere in a JSON tree whose key matches one of names
    (case / dash / underscore insensitive)."""
    wanted = {_norm(n) for n in names}
    stack = [data]
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            for key, value in node.items():
                if _norm(key) in wanted and value not in (None, "", [], {}):
                    return value
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _links(data):
    """Every {rel, href} link anywhere in a JSON tree."""
    found = []
    stack = [data]
    while stack:
        node = stack.pop(0)
        if isinstance(node, dict):
            if node.get("href") and (node.get("rel") or node.get("@rel")):
                found.append({"rel": str(node.get("rel") or node.get("@rel")), "href": node["href"]})
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _num(value):
    if isinstance(value, dict):
        value = value.get("amt", value.get("amount", value.get("value", 0)))
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _parcels(rate_request):
    """The rate request's IMPERIAL line items as Canada Post parcels (kg / cm,
    longest side first)."""
    parcels = []
    for item in rate_request.get("lineItems") or [{"weight": 1.0}]:
        kg = max(round(float(item.get("weight") or 0.0) * _KG_PER_LB, 3), 0.01)
        dims = sorted(
            (max(round(float(item.get(key) or 1.0) * _CM_PER_IN, 1), 0.1) for key in ("length", "width", "height")),
            reverse=True,
        )
        parcels.append({"weight": kg, "dimensions": {"length": dims[0], "width": dims[1], "height": dims[2]}})
    return parcels


def _cp_destination(to):
    """Rating destination: domestic postal code, US ZIP or country."""
    country = (to.get("countryCode") or "CA").upper()
    if country == "CA":
        return {"domestic": {"postalCode": _postal(to.get("postalCode"))}}
    if country == "US":
        return {"unitedStates": {"zipCode": re.sub(r"[^0-9-]", "", to.get("postalCode") or "")[:10]}}
    international = {"countryCode": country}
    if to.get("postalCode"):
        international["postalCode"] = _clip(to.get("postalCode"), 14)
    return {"international": international}


class ResCompanyCanadaPostDirect(models.Model):
    _inherit = "res.company"

    mh_cp_auto_manifest = fields.Boolean(
        string="Canada Post: Daily Manifest", default=True,
        help="Every weekday after the cut-off time, transmit the day's direct Canada Post "
        "shipments on a manifest (Canada Post bills shipments when they are manifested).")
    mh_cp_manifest_time = fields.Float(
        string="Canada Post: Manifest Cut-off", default=16.75,
        help="Local time (Eastern) after which the daily manifest is transmitted. A label made "
        "after the cut-off, or on a weekend, goes on the next weekday's manifest.")

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def _mh_cp_direct_active(self):
        self.ensure_one()
        company = self.sudo()
        return bool(
            company.mh_cp_connect_via == "direct"
            and company.mh_cp_username
            and company.mh_cp_password
            and company.mh_cp_customer_number
        )

    def _mh_cp_customer(self):
        number = re.sub(r"\D", "", self.sudo().mh_cp_customer_number or "")
        if not number:
            raise UserError(_("Enter the Canada Post Customer # on the Courier Connections tab first."))
        return number.zfill(10)

    def _mh_cp_contract(self):
        return re.sub(r"\D", "", self.sudo().mh_cp_contract_id or "")

    def _mh_cp_customer_path(self):
        number = self._mh_cp_customer()
        return "%s/%s/%s" % (CP_SHIPPING, number, number)

    def _mh_cp_token(self, force=False):
        """OAuth 2.0 client-credentials token for the app key / secret, kept
        until shortly before it expires."""
        self.ensure_one()
        company = self.sudo()
        key, secret = (company.mh_cp_username or "").strip(), (company.mh_cp_password or "").strip()
        if not (key and secret):
            raise UserError(_("Enter the Canada Post API Key and API Secret first."))
        cache_key = (self.id, key)
        cached = _CP_TOKENS.get(cache_key)
        if cached and not force and cached[1] > time.time() + 60:
            return cached[0]
        attempts = [
            # The portal's guide: client id / secret in the form body.
            dict(data={"grant_type": "client_credentials", "scope": "merchant",
                       "client_id": key, "client_secret": secret}),
            # Also accepted by some gateways: HTTP Basic.
            dict(data={"grant_type": "client_credentials", "scope": "merchant"}, auth=(key, secret)),
        ]
        last = None
        for attempt in attempts:
            try:
                response = requests.post(
                    CP_TOKEN_URL, headers={"Accept": "application/json",
                                           "Content-Type": "application/x-www-form-urlencoded"},
                    timeout=30, **attempt)
            except requests.RequestException as err:
                raise UserError(_("Could not reach Canada Post: %s") % err)
            last = response
            if response.status_code == 200:
                try:
                    data = response.json()
                except ValueError:
                    data = {}
                token = data.get("access_token")
                if token:
                    expires = float(data.get("expires_in") or 3600)
                    _CP_TOKENS[cache_key] = (token, time.time() + expires)
                    return token
        raise UserError(_("Canada Post refused the API Key / Secret (HTTP %(s)s):\n%(t)s") % {
            "s": last.status_code if last is not None else "-", "t": _short(last.text if last is not None else "")})

    def _mh_cp_call(self, method, url, payload=None, accept="application/json", timeout=45):
        """One API call with the Bearer token; a 401 gets one fresh token."""
        self.ensure_one()
        response = None
        for attempt in range(2):
            headers = {
                "Authorization": "Bearer %s" % self._mh_cp_token(force=bool(attempt)),
                "Accept": accept,
                "Accept-Language": "en-CA",
            }
            if payload is not None:
                headers["Content-Type"] = "application/json"
            try:
                response = requests.request(
                    method, url, headers=headers, timeout=timeout,
                    data=json.dumps(payload) if payload is not None else None)
            except requests.RequestException as err:
                raise UserError(_("Could not reach Canada Post: %s") % err)
            if response.status_code != 401:
                break
        return response

    @staticmethod
    def _mh_cp_json(response):
        try:
            return response.json()
        except ValueError:
            return {}

    def _mh_cp_errors(self, response):
        data = self._mh_cp_json(response)
        messages = []
        stack = [data]
        while stack:
            node = stack.pop(0)
            if isinstance(node, dict):
                code = node.get("errorCode") or node.get("code")
                text = node.get("message") or node.get("description")
                if text and isinstance(text, str):
                    messages.append("Canada Post %s: %s" % (code, text) if code else "Canada Post: %s" % text)
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
            elif isinstance(node, list):
                stack.extend(node)
        if not messages and isinstance(data, dict):
            for key in ("detail", "moreInformation", "httpMessage", "title"):
                if data.get(key):
                    messages.append("Canada Post: %s" % data[key])
                    break
        return messages

    def _mh_cp_fail(self, what, response):
        errors = self._mh_cp_errors(response)
        return UserError(_("Canada Post %(what)s failed (HTTP %(status)s):\n%(detail)s") % {
            "what": what, "status": response.status_code,
            "detail": "\n".join(errors) or _short(response.text)})

    # ------------------------------------------------------------------
    # mailing date / group
    # ------------------------------------------------------------------
    def _mh_cp_local_now(self):
        return datetime.now(pytz.timezone(CP_TZ))

    def _mh_cp_mailing_date(self):
        """Today, or the next weekday when it is a weekend or past the cut-off -
        the manifest the shipment will go on."""
        now = self._mh_cp_local_now()
        day = now.date()
        cutoff = self.sudo().mh_cp_manifest_time or 16.75
        if now.hour + now.minute / 60.0 >= cutoff:
            day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        return day

    @staticmethod
    def _mh_cp_group_id(day):
        return "ODOO%s" % day.strftime("%Y%m%d")

    # ------------------------------------------------------------------
    # rates
    # ------------------------------------------------------------------
    def _mh_cp_rate_parcel(self, rate_request, parcel):
        payload = {
            "customerNumber": self._mh_cp_customer(),
            "quoteType": "commercial",
            "expectedMailingDate": self._mh_cp_mailing_date().isoformat(),
            "parcelCharacteristics": parcel,
            "originPostalCode": _postal((rate_request.get("from") or {}).get("postalCode")),
            "destination": _cp_destination(rate_request.get("to") or {}),
        }
        contract = self._mh_cp_contract()
        if contract:
            payload["contractId"] = contract
        response = self._mh_cp_call("POST", CP_RATING + "/prices", payload)
        if response.status_code != 200:
            return {}, self._mh_cp_errors(response) or ["Canada Post answered HTTP %s: %s" % (
                response.status_code, _short(response.text, 300))]
        data = self._mh_cp_json(response)
        items = data if isinstance(data, list) else (_find(data, "priceQuotes", "price-quotes") or [])
        if isinstance(items, dict):
            items = items.get("priceQuote") or items.get("price-quote") or [items]
        quotes = {}
        for quote in items if isinstance(items, list) else []:
            code = _find(quote, "serviceCode")
            if not code:
                continue
            details = _find(quote, "priceDetails") or {}
            due = _num(details.get("due") if isinstance(details, dict) else 0)
            taxes = 0.0
            tax_block = (details.get("taxes") if isinstance(details, dict) else None) or {}
            for tax in ("gst", "pst", "hst"):
                taxes += _num(tax_block.get(tax))
            quotes[code] = {
                "service_code": code,
                "service_name": _find(quote, "serviceName") or code,
                "amount": round(due - taxes, 2),
                "total_with_tax": round(due, 2),
                "transit_days": str(_find(quote, "expectedTransitTime") or ""),
            }
        return quotes, []

    def _mh_cp_get_rates(self, rate_request):
        """(estimates, messages); several boxes are rated one by one and summed
        per service (a service is kept only when every box got it)."""
        self.ensure_one()
        key = (self.id, self.sudo().mh_cp_environment, json.dumps(rate_request, sort_keys=True))
        now = time.time()
        cached = _CP_CACHE.get(key)
        if cached and now - cached[0] < _CP_CACHE_TTL:
            return cached[1]
        totals, messages = None, []
        for parcel in _parcels(rate_request):
            quotes, errors = self._mh_cp_rate_parcel(rate_request, parcel)
            messages += errors
            if totals is None:
                totals = quotes
                continue
            totals = {
                code: dict(quote,
                           amount=round(quote["amount"] + quotes[code]["amount"], 2),
                           total_with_tax=round(quote["total_with_tax"] + quotes[code]["total_with_tax"], 2))
                for code, quote in totals.items() if code in quotes
            }
        estimates = list((totals or {}).values())
        result = (estimates, messages)
        if estimates:
            if len(_CP_CACHE) > _CP_CACHE_MAX:
                _CP_CACHE.clear()
            _CP_CACHE[key] = (now, result)
        return result

    def _mh_cp_shiptime_services(self):
        """{service code: (shiptime carrier id, service name)} for Canada Post."""
        self.ensure_one()
        found = {}
        services = self.sudo().mh_shipengine_service_ids.filtered(
            lambda s: s.active and (s.carrier_code or "").startswith("canada_post"))
        for service in services:
            found.setdefault(service.service_code or "", (
                service.carrier_id.shipengine_carrier_id or "", service.name or ""))
        return found

    def _mh_cp_direct_quotes(self, rate_request):
        self.ensure_one()
        estimates, messages = self._mh_cp_get_rates(rate_request)
        services = self._mh_cp_shiptime_services()
        carrier_ids = [v[0] for v in services.values() if v[0]]
        fallback_carrier = carrier_ids[0] if carrier_ids else "canada_post_direct"
        suffix = " (Canada Post Test)" if self.sudo().mh_cp_environment == "test" else ""
        quotes = []
        for est in estimates:
            match = services.get(est["service_code"])
            quotes.append({
                "carrier_id": match[0] if match else fallback_carrier,
                "carrier_code": "canada_post",
                "carrier_name": "Canada Post",
                "service_code": est["service_code"],
                "service_name": (match[1] if match else est["service_name"]) + suffix,
                "rate_id": CP_DIRECT_RATE_PREFIX + est["service_code"],
                "amount": est["amount"],
                "total_with_tax": est["total_with_tax"],
                "currency": "CAD",
                "delivery_days": est["transit_days"] or "",
                "is_shiptime_carrier": False,
                "cutoff_time": "",
                "raw": est,
            })
        return quotes, messages

    def _mh_shiptime_get_quotes(self, rate_request):
        if not self._mh_cp_direct_active():
            return super()._mh_shiptime_get_quotes(rate_request)
        origin = ((rate_request.get("from") or {}).get("countryCode") or "").upper()
        destination = ((rate_request.get("to") or {}).get("countryCode") or "").upper()
        if origin != "CA" or not destination:
            return super()._mh_shiptime_get_quotes(rate_request)

        other_error = False
        try:
            quotes, messages = super()._mh_shiptime_get_quotes(rate_request)
        except UserError as exc:
            other_error = exc
            quotes, messages = [], [str(exc)]
        quotes = [q for q in quotes if not (q.get("carrier_code") or "").startswith("canada_post")]
        try:
            cp_quotes, cp_messages = self._mh_cp_direct_quotes(rate_request)
        except UserError as exc:
            cp_quotes, cp_messages = [], [str(exc)]
        except Exception as exc:  # noqa: BLE001 - never lose the other couriers over Canada Post
            _logger.exception("Canada Post direct rating failed")
            cp_quotes, cp_messages = [], ["Canada Post: %s" % exc]
        if other_error and not cp_quotes:
            raise other_error
        return quotes + cp_quotes, list(messages) + list(cp_messages)

    # ------------------------------------------------------------------
    # labels
    # ------------------------------------------------------------------
    def _mh_cp_is_cp_label(self, carrier_id, service_id):
        if not self._mh_cp_direct_active():
            return False
        carrier = str(carrier_id or "")
        cp_ids = {v[0] for v in self._mh_cp_shiptime_services().values() if v[0]}
        code = str(service_id or "")
        return (carrier in cp_ids or carrier == "canada_post_direct") and code.startswith(("DOM.", "USA.", "INT."))

    def _mh_cp_route_create_shipment(self, rate_request, ref1="", ref2=""):
        service = self.env.context.get(CP_SERVICE_CTX)
        if not service:
            raise UserError(_(
                "Canada Post is set to Direct. Create this label from the delivery's "
                "rate shop (Get Rates, then Print Label on a Canada Post rate)."))
        return self._mh_cp_create_shipment(rate_request, service, ref1=ref1, ref2=ref2)

    def _mh_cp_check_labels_allowed(self):
        """Test-app labels are free; only Production honours 'Rates only -
        block label purchase'."""
        if self.sudo().mh_cp_environment == "production":
            self.with_context(**{CP_SERVICE_CTX: False})._mh_shiptime_check_labels_allowed()

    def _mh_cp_party(self, address, sender=False):
        name = _clip(address.get("attention") or address.get("companyName") or "Receiving", 44)
        company = _clip(address.get("companyName"), 44)
        if company.lower() == name.lower():
            company = ""
        country = (address.get("countryCode") or "CA").upper()
        details = {
            "addressLine1": _clip(address.get("streetAddress"), 44) or "-",
            "city": _clip(address.get("city"), 40),
            "countryCode": country,
        }
        if address.get("state"):
            details["provState"] = _clip(address.get("state"), 20 if country not in ("CA", "US") else 2)
        if address.get("postalCode"):
            details["postalZipCode"] = (_postal(address.get("postalCode")) if country in ("CA", "US")
                                        else _clip(address.get("postalCode"), 14))
        if address.get("streetAddress2"):
            details["addressLine2"] = _clip(address.get("streetAddress2"), 44)
        phone = _phone(address.get("phone") or self.partner_id.phone)
        if sender:
            return {"name": name, "company": company or name, "contactPhone": phone, "addressDetails": details}
        party = {"name": name, "clientVoiceNumber": phone, "addressDetails": details}
        if company:
            party["company"] = company
        return party

    def _mh_cp_shipment_payload(self, rate_request, service_code, parcel, day, ref1="", ref2=""):
        customer = self._mh_cp_customer()
        settlement = {"paidByCustomer": customer, "intendedMethodOfPayment": "Account"}
        contract = self._mh_cp_contract()
        if contract:
            settlement["contractId"] = contract
        spec = {
            "serviceCode": service_code,
            "sender": self._mh_cp_party(rate_request.get("from") or {}, sender=True),
            "destination": self._mh_cp_party(rate_request.get("to") or {}),
            "parcelCharacteristics": parcel,
            "printPreferences": {"outputFormat": "4x6"},
            "preferences": {"showPackingInstructions": False, "showPostageRate": False, "showInsuredValue": False},
            "settlementInfo": settlement,
        }
        if not service_code.startswith("DOM."):
            # Parcels leaving Canada: non-delivery handling and customs.
            spec["options"] = [{"optionCode": "RASE"}]
            spec["customs"] = self._mh_cp_customs(rate_request, parcel)
        refs = {}
        if ref1:
            refs["customerRef1"] = _clip(ref1, 35)
        if ref2:
            refs["customerRef2"] = _clip(ref2, 35)
        if refs:
            spec["references"] = refs
        return {
            "groupId": self._mh_cp_group_id(day),
            "requestedShippingPoint": _postal((rate_request.get("from") or {}).get("postalCode")),
            "expectedMailingDate": day.isoformat(),
            "deliverySpec": spec,
        }

    def _mh_cp_customs(self, rate_request, parcel):
        """One lump-sum customs line, the convention (Commercial Invoice
        (Equine), ShipTime customsInvoice): HS 4201, harness & saddlery, made in
        Ontario, Canada, at the order's goods value - in CAD, split over the
        boxes by weight."""
        invoice = rate_request.get("customsInvoice") or {}
        item = (invoice.get("invoiceItems") or [{}])[0]
        value = float(item.get("unitPrice") or 0) / 100.0 * float(item.get("quantity") or 1)
        if not value:
            raise UserError(_(
                "No customs value for this shipment: make the label from the delivery of a "
                "sales order (the goods on the order are the customs value)."))
        currency = (invoice.get("currency") or "CAD").upper()
        if currency != "CAD" and value:
            source = self.env["res.currency"].search([("name", "=", currency)], limit=1)
            cad = self.env["res.currency"].search([("name", "=", "CAD")], limit=1)
            if source and cad:
                value = source._convert(value, cad, self, fields.Date.context_today(self))
        parcels = _parcels(rate_request)
        total_kg = sum(p["weight"] for p in parcels) or parcel["weight"]
        share = parcel["weight"] / total_kg if total_kg else 1.0
        value = max(round(value * share, 2), 1.0)
        return {
            "currency": "CAD",
            "reasonForExport": "SOG",
            "skuList": [{
                "customsNumberOfUnits": 1,
                "customsDescription": "Harness, saddlery and leads",
                "hsTariffCode": "4201.00",
                "unitWeight": min(round(parcel["weight"], 3), 99.999),
                "customsValuePerUnit": min(value, 99999.99),
                "countryOfOrigin": "CA",
                "provinceOfOrigin": (self.partner_id.state_id.code or "ON"),
            }],
        }

    def _mh_cp_fetch_pdf(self, href):
        for attempt in range(4):
            response = self._mh_cp_call("GET", href, accept="application/pdf", timeout=60)
            if response.status_code == 200 and response.content[:4] == b"%PDF":
                return response.content
            if response.status_code == 200:
                # Some artifacts come back as JSON with base64 content.
                data = self._mh_cp_json(response)
                blob = _find(data, "content", "data", "file", "document")
                if isinstance(blob, str):
                    try:
                        content = base64.b64decode(blob)
                        if content[:4] == b"%PDF":
                            return content
                    except Exception:  # noqa: BLE001
                        pass
            time.sleep(1 + attempt)
        return b""

    def _mh_cp_delete(self, shipment_id):
        response = self._mh_cp_call("DELETE", "%s/shipments/%s" % (self._mh_cp_customer_path(), shipment_id))
        if response.status_code not in (200, 202, 204):
            raise self._mh_cp_fail(_("void of shipment %s") % shipment_id, response)

    def _mh_cp_create_shipment(self, rate_request, service_code, ref1="", ref2=""):
        """Buy one Canada Post shipment per box. Returns a ShipTime-shaped dict
        so the delivery stores it like any other label."""
        self.ensure_one()
        self._mh_cp_check_labels_allowed()
        day = self._mh_cp_mailing_date()
        created = []  # (shipment id, pin, label href, raw)
        pdfs = []
        try:
            for parcel in _parcels(rate_request):
                payload = self._mh_cp_shipment_payload(rate_request, service_code, parcel, day, ref1=ref1, ref2=ref2)
                _logger.info("Canada Post create shipment %s (%s)", service_code, self.sudo().mh_cp_environment)
                response = self._mh_cp_call("POST", "%s/shipments" % self._mh_cp_customer_path(), payload, timeout=90)
                if response.status_code not in (200, 201):
                    raise self._mh_cp_fail(_("label"), response)
                data = self._mh_cp_json(response)
                shipment_id = str(_find(data, "shipmentId") or "")
                pin = str(_find(data, "trackingPin") or "")
                links = _links(data)
                href = next((l["href"] for l in links if l["rel"].lower() == "label"), "")
                if not shipment_id:
                    match = next((re.search(r"/shipments?/(\d+)", l["href"]) for l in links
                                  if re.search(r"/shipments?/(\d+)", l["href"])), None)
                    shipment_id = match.group(1) if match else ""
                if not shipment_id:
                    raise UserError(_("Canada Post did not return a shipment id:\n%s") % _short(response.text))
                created.append((shipment_id, pin, href, response.text))
                pdf = self._mh_cp_fetch_pdf(href) if href else b""
                if not pdf:
                    raise UserError(_("Canada Post created shipment %(id)s but its label could not be fetched. It has been voided.\n%(raw)s") % {
                        "id": shipment_id, "raw": _short(response.text, 800)})
                pdfs.append(pdf)
        except Exception:
            for shipment_id, _pin, _href, _raw in created:
                try:
                    self._mh_cp_delete(shipment_id)
                except Exception:  # noqa: BLE001
                    _logger.exception("Canada Post: could not void %s after a failed label", shipment_id)
            raise

        ids = [c[0] for c in created]
        pins = [c[1] for c in created if c[1]]
        key = ",".join(ids)
        content = pdfs[0] if len(pdfs) == 1 else merge_pdf(pdfs)
        if len(_CP_LABELS) > 50:
            _CP_LABELS.clear()
        _CP_LABELS[key] = content
        environment = self.sudo().mh_cp_environment
        Shipment = self.env["mh.cp.shipment"].sudo()
        for shipment_id, pin, href, raw in created:
            Shipment.create({
                "company_id": self.id,
                "shipment_id": shipment_id,
                "tracking_pin": pin,
                "label_href": href,
                "group_id": self._mh_cp_group_id(day),
                "mailing_date": day,
                "environment": environment,
                "service_code": service_code,
                "order_ref": ref1,
                "picking_ref": ref2,
                "raw_response": raw,
            })
        return {
            "shipId": "CP-%s" % key,
            "canadaPostShipments": ids,
            "canadaPostGroup": self._mh_cp_group_id(day),
            "canadaPostEnvironment": environment,
            "trackingNumbers": pins or ids,
            "labelUrl": False,
            "carrierTrackingUrl": "https://www.canadapost-postescanada.ca/track-reperage/en#/search?searchFor=%s" % (pins[0] if pins else ""),
        }

    def _mh_cp_label_pdf(self, key):
        self.ensure_one()
        cached = _CP_LABELS.pop(key, None)
        if cached:
            return cached
        pdfs = []
        for record in self.env["mh.cp.shipment"].sudo().search([("shipment_id", "in", key.split(","))]):
            if record.label_href:
                pdf = self._mh_cp_fetch_pdf(record.label_href)
                if pdf:
                    pdfs.append(pdf)
        if not pdfs:
            return b""
        return pdfs[0] if len(pdfs) == 1 else merge_pdf(pdfs)

    def _mh_cp_void(self, key):
        """Void every shipment of a delivery: delete it while it is not on a
        manifest, ask for a refund once it is. Returns a line for the chatter."""
        self.ensure_one()
        notes = []
        records = self.env["mh.cp.shipment"].sudo().search([("shipment_id", "in", key.split(","))])
        known = {r.shipment_id: r for r in reversed(records)}  # newest wins
        for shipment_id in key.split(","):
            record = known.get(shipment_id)
            if record and record.state == "transmitted":
                response = self._mh_cp_call(
                    "POST", "%s/shipments/%s/refund" % (self._mh_cp_customer_path(), shipment_id),
                    {"email": self.email or self.partner_id.email or ""})
                if response.status_code not in (200, 201, 202):
                    raise self._mh_cp_fail(_("refund request for %s") % shipment_id, response)
                ticket = str(_find(self._mh_cp_json(response), "serviceTicketId") or "")
                record.write({"state": "refund", "refund_ticket": ticket})
                notes.append(_("%(id)s was already manifested - refund requested (ticket %(t)s)") % {
                    "id": shipment_id, "t": ticket or "-"})
            else:
                self._mh_cp_delete(shipment_id)
                if record:
                    record.state = "voided"
                notes.append(_("%s voided") % shipment_id)
        return "; ".join(notes)

    # ------------------------------------------------------------------
    # manifest
    # ------------------------------------------------------------------
    def _mh_cp_group_shipment_ids(self, group_id):
        response = self._mh_cp_call("GET", "%s/shipments?groupId=%s" % (self._mh_cp_customer_path(), group_id))
        if response.status_code != 200:
            return None
        ids = set()
        for link in _links(self._mh_cp_json(response)):
            match = re.search(r"/shipments?/(\d+)", link["href"])
            if match:
                ids.add(match.group(1))
        return sorted(ids)

    def _mh_cp_transmit(self, until=None, manual=False):
        """Transmit the pending direct shipments (mailing date <= until) on a
        manifest. Returns the mh.cp.manifest record, or False when nothing was
        pending."""
        self.ensure_one()
        environment = self.sudo().mh_cp_environment
        Shipment = self.env["mh.cp.shipment"].sudo()
        domain = [("company_id", "=", self.id), ("state", "=", "created"), ("environment", "=", environment)]
        if until:
            domain.append(("mailing_date", "<=", until))
        pending = Shipment.search(domain)
        if not pending:
            return False
        groups = sorted(set(pending.mapped("group_id")))
        known = set(pending.mapped("shipment_id"))
        excluded = []
        for group in groups:
            excluded += [i for i in (self._mh_cp_group_shipment_ids(group) or []) if i not in known]
        partner = self.partner_id
        origin = _postal(partner.zip)
        payload = {
            "groupIds": groups,
            "requestedShippingPoint": origin,
            "detailedManifests": True,
            "methodOfPayment": "Account",
            "manifestAddress": {
                "manifestCompany": _clip(self.name, 44),
                "phoneNumber": _phone(partner.phone),
                "addressDetails": {
                    "addressLine1": _clip(partner.street, 44),
                    "city": _clip(partner.city, 40),
                    "provState": partner.state_id.code or "",
                    "countryCode": "CA",
                    "postalZipCode": origin,
                },
            },
        }
        if excluded:
            payload["excludedShipments"] = excluded
        Manifest = self.env["mh.cp.manifest"].sudo()
        response = self._mh_cp_call("POST", "%s/manifests" % self._mh_cp_customer_path(), payload, timeout=120)
        if response.status_code not in (200, 201, 202):
            error = self._mh_cp_fail(_("manifest"), response)
            Manifest.create({
                "company_id": self.id, "environment": environment, "state": "failed",
                "group_ids": ", ".join(groups), "shipment_count": len(pending),
                "manual": manual, "message": str(error), "raw_response": response.text,
            })
            if manual:
                raise error
            _logger.warning("Canada Post manifest failed: %s", error)
            return False
        hrefs = [l["href"] for l in _links(self._mh_cp_json(response)) if l["rel"].lower() == "manifest"]
        po_numbers, pdfs, raws, problems = [], [], [response.text], []
        for href in hrefs:
            detail = None
            for attempt in range(4):
                detail = self._mh_cp_call("GET", href)
                # 9153 = manifest not ready yet: pause and ask again. Anything
                # else is final.
                if detail.status_code == 200 or "9153" not in (detail.text or ""):
                    break
                time.sleep(2 + attempt)
            if detail is None or detail.status_code != 200:
                problems.append("%s: HTTP %s" % (href.rsplit("/", 1)[-1], detail.status_code if detail is not None else "-"))
                continue
            raws.append(detail.text)
            data = self._mh_cp_json(detail)
            po = _find(data, "poNumber")
            if po:
                po_numbers.append(str(po))
            for link in _links(data):
                if link["rel"].lower() == "artifact":
                    pdf = self._mh_cp_fetch_pdf(link["href"])
                    if pdf:
                        pdfs.append(pdf)
        manifest = Manifest.create({
            "company_id": self.id,
            "environment": environment,
            "state": "done",
            "group_ids": ", ".join(groups),
            "po_numbers": ", ".join(po_numbers),
            "manifest_links": "\n".join(hrefs),
            "shipment_count": len(pending),
            "excluded_ids": ", ".join(excluded),
            "manual": manual,
            "raw_response": "\n\n".join(raws),
            "message": _("%(n)s shipment(s) transmitted.%(ex)s%(pr)s") % {
                "n": len(pending),
                "ex": (_(" Left off (not known to Odoo): %s") % ", ".join(excluded)) if excluded else "",
                "pr": (_(" Manifest details could not be read (%s) - the PDF is in your Canada Post account.")
                       % ", ".join(problems)) if problems else ""},
        })
        if pdfs:
            content = pdfs[0] if len(pdfs) == 1 else merge_pdf(pdfs)
            attachment = self.env["ir.attachment"].sudo().create({
                "name": "Canada Post Manifest %s.pdf" % (", ".join(po_numbers) or manifest.name),
                "type": "binary",
                "datas": base64.b64encode(content),
                "res_model": "mh.cp.manifest",
                "res_id": manifest.id,
                "mimetype": "application/pdf",
            })
            manifest.attachment_id = attachment.id
        pending.write({"state": "transmitted", "manifest_id": manifest.id})
        return manifest

    @api.model
    def _cron_mh_cp_manifest(self):
        for company in self.sudo().search([("mh_cp_connect_via", "=", "direct"), ("mh_cp_auto_manifest", "=", True)]):
            if not company._mh_cp_direct_active():
                continue
            now = company._mh_cp_local_now()
            if now.weekday() >= 5 or now.hour + now.minute / 60.0 < (company.mh_cp_manifest_time or 16.75):
                continue
            try:
                company._mh_cp_transmit(until=now.date())
            except Exception:  # noqa: BLE001 - one company must not stop the others
                _logger.exception("Canada Post daily manifest failed for %s", company.name)

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def action_mh_cp_test_connection(self):
        """New-portal test: get a token, then price a parcel."""
        self.ensure_one()
        self._mh_cp_token(force=True)
        return self.action_mh_cp_test_rate()

    def action_mh_cp_transmit_now(self):
        self.ensure_one()
        manifest = self._mh_cp_transmit(manual=True)
        if not manifest:
            raise UserError(_("No direct Canada Post shipments are waiting for a manifest."))
        return {
            "type": "ir.actions.act_window",
            "res_model": "mh.cp.manifest",
            "res_id": manifest.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_mh_cp_test_rate(self):
        """Rate a 5 lb box from the company to Montreal QC and list the services."""
        self.ensure_one()
        rate_request = {
            "from": self._mh_shiptime_address(self.partner_id),
            "to": {"companyName": "Rate Test", "attention": "Rate Test",
                   "streetAddress": "275 Notre-Dame St E", "city": "Montreal",
                   "state": "QC", "countryCode": "CA", "postalCode": "H2Y 1C6", "phone": "5145550100"},
            "lineItems": [{"weight": 5.0, "length": 12, "width": 10, "height": 6}],
        }
        _CP_CACHE.clear()
        estimates, messages = self._mh_cp_get_rates(rate_request)
        if not estimates:
            raise UserError(_("Canada Post returned no rates.\n%s") % "\n".join(messages or ["-"]))
        return _notify(
            _("Canada Post Connected - Rates (5 lb to Montreal QC)"),
            ", ".join("%s %.2f" % (e["service_code"], e["amount"]) for e in estimates),
            sticky=True,
        )


class MhCpShipment(models.Model):
    _name = "mh.cp.shipment"
    _description = "Canada Post Direct Shipment"
    _order = "id desc"
    _rec_name = "shipment_id"

    company_id = fields.Many2one("res.company", required=True, index=True)
    shipment_id = fields.Char(required=True, index=True)
    tracking_pin = fields.Char()
    label_href = fields.Char()
    group_id = fields.Char(index=True)
    mailing_date = fields.Date(index=True)
    environment = fields.Selection([("test", "Test"), ("production", "Production")])
    service_code = fields.Char()
    order_ref = fields.Char(string="Order")
    picking_ref = fields.Char(string="Delivery")
    state = fields.Selection([
        ("created", "Awaiting Manifest"),
        ("transmitted", "Manifested"),
        ("voided", "Voided"),
        ("refund", "Refund Requested"),
    ], default="created", required=True, index=True)
    manifest_id = fields.Many2one("mh.cp.manifest", ondelete="set null")
    refund_ticket = fields.Char()
    raw_response = fields.Text(string="Canada Post Response")


class MhCpManifest(models.Model):
    _name = "mh.cp.manifest"
    _description = "Canada Post Manifest"
    _order = "id desc"

    name = fields.Char(compute="_compute_name", store=True)
    company_id = fields.Many2one("res.company", required=True)
    environment = fields.Selection([("test", "Test"), ("production", "Production")])
    state = fields.Selection([("done", "Transmitted"), ("failed", "Failed")], required=True)
    manual = fields.Boolean(string="Sent by Hand")
    group_ids = fields.Char(string="Groups")
    po_numbers = fields.Char(string="Manifest PO #")
    manifest_links = fields.Text()
    shipment_count = fields.Integer(string="Shipments")
    excluded_ids = fields.Char(string="Left Off")
    message = fields.Text()
    raw_response = fields.Text(string="Canada Post Response")
    attachment_id = fields.Many2one("ir.attachment", string="Manifest PDF")
    shipment_ids = fields.One2many("mh.cp.shipment", "manifest_id")

    @api.depends("create_date", "po_numbers")
    def _compute_name(self):
        for manifest in self:
            stamp = fields.Datetime.context_timestamp(manifest, manifest.create_date or fields.Datetime.now())
            manifest.name = "%s %s" % (stamp.strftime("%Y-%m-%d %H:%M"), manifest.po_numbers or "")

    def action_open_pdf(self):
        self.ensure_one()
        if not self.attachment_id:
            raise UserError(_("Canada Post did not send a manifest PDF for this one."))
        return {"type": "ir.actions.act_url", "url": "/web/content/%s?download=false" % self.attachment_id.id, "target": "new"}
