"""DHL Express straight from DHL (MyDHL API 3.4.1, REST, HTTP Basic).

The MyDHL API key / secret from developer.dhl.com sign every call; the DHL
Express account number is the shipper (and payer) account. Test uses
express.api.dhl.com/mydhlapi/test (nothing is billed or picked up),
Production express.api.dhl.com/mydhlapi.

DHL Express is rated for shipments from Canada to the USA and abroad only:
Purolator, Loomis, Canada Post and UPS cover Canada.

* Rates: POST /rates with every box, the order's goods value for customs.
  Each DHL product (P = Express Worldwide, Y = Express 12:00, ...) is one
  MH Shipping service on the "DHL Express" courier; Test Connection creates
  them.
* Labels: POST /shipments, one shipment with a piece per box. The order's
  goods go on one lump-sum commercial invoice line (HS 4201, made in Canada)
  sent to DHL electronically (Paperless Trade, service WY) when that is
  switched on; the invoice PDF DHL renders is kept on the shipment record
  either way, to print when Paperless Trade is off.
* Void: the MyDHL API has no void for a shipment. Voiding clears the label in
  Odoo and marks the shipment voided; DHL only bills a shipment it picks up
  or scans, so an unused label costs nothing.
"""

import base64
import json
import logging
import math
import re
import time
import uuid
from datetime import datetime, timedelta

import pytz
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools.pdf import merge_pdf

from .direct_couriers import ENVIRONMENTS, _notify, _short

_logger = logging.getLogger(__name__)

DHL_URLS = {
    "test": "https://express.api.dhl.com/mydhlapi/test",
    "production": "https://express.api.dhl.com/mydhlapi",
}
DHL_API_VERSION = "3.4.1"
DHL_CARRIER_ID = "dhl_direct"
DHL_CARRIER_CODE = "dhl_express"
DHL_DIRECT_RATE_PREFIX = "dhl-direct:"
DHL_SERVICE_CTX = "mh_dhl_product_code"
DHL_VALIDATE_CTX = "mh_dhl_validate_only"
DHL_TZ = "America/Toronto"
DHL_TRACK_URL = "https://www.dhl.com/ca-en/home/tracking/tracking-express.html?submit=1&tracking-id=%s"
_DHL_CACHE = {}
_DHL_CACHE_TTL = 300
_DHL_CACHE_MAX = 200
_DHL_LABELS = {}  # shipment number -> label PDF, between buying and storing it

CUSTOMS_DESCRIPTION = "Harness, saddlery and leads"
CUSTOMS_HS_CODE = "420100"


def _clip(value, length):
    return (value or "").strip()[:length]


def _num(value):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _phone(value, fallback="5555550100"):
    value = (value or "").strip()
    digits = re.sub(r"\D", "", value)
    if len(digits) < 7:
        return fallback
    return ("+" + digits) if value.startswith("+") else digits[:15]


def _product_name(name, code):
    name = " ".join((name or "").split()).title() or code
    return name if name.lower().startswith("dhl") else "DHL %s" % name


class ResCompanyDhlDirect(models.Model):
    _inherit = "res.company"

    mh_dhl_environment = fields.Selection(ENVIRONMENTS, string="DHL Environment", default="test", required=True)
    mh_dhl_api_key = fields.Char(string="DHL API Key", copy=False, groups="base.group_system")
    mh_dhl_api_secret = fields.Char(string="DHL API Secret", copy=False, groups="base.group_system")
    mh_dhl_account = fields.Char(string="DHL Express Account #", copy=False)
    mh_dhl_paperless = fields.Boolean(
        string="DHL Paperless Trade", default=True,
        help="Send the commercial invoice to DHL electronically (service WY). Turn it off if "
        "DHL has not enabled Paperless Trade on the account: the invoice PDF is then kept on "
        "the DHL shipment to print and attach.")
    mh_dhl_label_template = fields.Char(
        string="DHL Label Template", default="ECOM26_A6_002",
        help="DHL label template: ECOM26_A6_002 is a 4x6 label, ECOM26_84_001 the DHL "
        "standard 4x8 label.")

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def _mh_dhl_direct_active(self):
        self.ensure_one()
        company = self.sudo()
        return bool(company.mh_dhl_api_key and company.mh_dhl_api_secret and company.mh_dhl_account)

    def _mh_dhl_account_number(self):
        number = re.sub(r"\s", "", self.sudo().mh_dhl_account or "")
        if not number:
            raise UserError(_("Enter the DHL Express Account # on the Courier Connections tab first."))
        return number

    def _mh_dhl_call(self, method, path, payload=None, timeout=60):
        self.ensure_one()
        company = self.sudo()
        key, secret = (company.mh_dhl_api_key or "").strip(), (company.mh_dhl_api_secret or "").strip()
        if not (key and secret):
            raise UserError(_("Enter the DHL API Key and API Secret first."))
        headers = {
            "Accept": "application/json",
            "Message-Reference": uuid.uuid4().hex,
            "Message-Reference-Date": datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT"),
            "Plugin-Name": "Odoo",
            "Shipping-System-Platform-Name": "Odoo",
            "x-version": DHL_API_VERSION,
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        url = DHL_URLS[company.mh_dhl_environment or "test"] + path
        try:
            return requests.request(
                method, url, auth=(key, secret), headers=headers, timeout=timeout,
                data=json.dumps(payload) if payload is not None else None)
        except requests.RequestException as err:
            raise UserError(_("Could not reach DHL Express: %s") % err)

    @staticmethod
    def _mh_dhl_json(response):
        try:
            return response.json()
        except ValueError:
            return {}

    def _mh_dhl_errors(self, response):
        data = self._mh_dhl_json(response)
        if not isinstance(data, dict) or not data:
            return [_short(response.text)]
        lines = ["DHL %s: %s" % (data.get("status") or response.status_code,
                                 data.get("detail") or data.get("message") or data.get("title") or "")]
        lines += [str(d) for d in (data.get("additionalDetails") or [])]
        return lines

    def _mh_dhl_fail(self, what, response):
        if response.status_code == 401:
            return UserError(_("DHL refused the API Key / Secret (HTTP 401). Check they are for the %s environment.")
                             % dict(ENVIRONMENTS)[self.sudo().mh_dhl_environment])
        return UserError(_("DHL %(what)s failed (HTTP %(s)s):\n%(d)s") % {
            "what": what, "s": response.status_code, "d": "\n".join(self._mh_dhl_errors(response))})

    def _mh_dhl_ship_time(self):
        """Planned ship date/time: now, or the next weekday at 10:00 after 17:00
        and at weekends, with the Toronto UTC offset DHL wants."""
        tz = pytz.timezone(DHL_TZ)
        moment = datetime.now(tz) + timedelta(minutes=10)
        if moment.hour >= 17 or moment.weekday() >= 5:
            moment = (moment + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
            while moment.weekday() >= 5:
                moment += timedelta(days=1)
            moment = tz.localize(moment.replace(tzinfo=None))
        offset = moment.strftime("%z")
        return "%sGMT%s:%s" % (moment.strftime("%Y-%m-%dT%H:%M:%S"), offset[:3], offset[3:])

    # ------------------------------------------------------------------
    # request building
    # ------------------------------------------------------------------
    @staticmethod
    def _mh_dhl_place(address, full=False):
        country = (address.get("countryCode") or "CA").upper()
        place = {
            "postalCode": _clip(address.get("postalCode"), 12) or "0",
            "cityName": _clip(address.get("city"), 45),
            "countryCode": country,
        }
        if address.get("state") and country in ("CA", "US"):
            place["provinceCode"] = _clip(address.get("state"), 2).upper()
        if full:
            place["addressLine1"] = _clip(address.get("streetAddress"), 45) or "-"
            if address.get("streetAddress2"):
                place["addressLine2"] = _clip(address.get("streetAddress2"), 45)
        return place

    def _mh_dhl_party(self, address):
        name = _clip(address.get("companyName") or address.get("attention") or "Receiver", 100)
        contact = {
            "phone": _phone(address.get("phone") or self.partner_id.phone),
            "companyName": name,
            "fullName": _clip(address.get("attention") or name, 255),
        }
        if address.get("email"):
            contact["email"] = _clip(address.get("email"), 70)
        return {"postalAddress": self._mh_dhl_place(address, full=True), "contactInformation": contact}

    @staticmethod
    def _mh_dhl_packages(rate_request, refs=()):
        packages = []
        for item in rate_request.get("lineItems") or [{"weight": 1.0}]:
            dims = sorted((max(math.ceil(_num(item.get(k)) or 1.0), 1) for k in ("length", "width", "height")),
                          reverse=True)
            package = {
                "weight": max(round(_num(item.get("weight")), 2), 0.1),
                "dimensions": {"length": dims[0], "width": dims[1], "height": dims[2]},
            }
            references = [{"value": _clip(r, 35), "typeCode": "CU"} for r in refs if r][:1]
            if references:
                package["customerReferences"] = references
            packages.append(package)
        return packages

    def _mh_dhl_customs_value(self, rate_request, required=False):
        """(value, currency) of the order's goods, from the lump-sum
        customs line the rate request carries for shipments abroad."""
        invoice = rate_request.get("customsInvoice") or {}
        item = (invoice.get("invoiceItems") or [{}])[0]
        value = _num(item.get("unitPrice")) / 100.0 * (_num(item.get("quantity")) or 1.0)
        if not value and required:
            raise UserError(_(
                "No customs value for this shipment: make the label from the delivery of a "
                "sales order (the goods on the order are the customs value)."))
        return round(value, 2), (invoice.get("currency") or "CAD").upper()

    # ------------------------------------------------------------------
    # rates
    # ------------------------------------------------------------------
    def _mh_dhl_get_rates(self, rate_request):
        """(estimates, messages) for every DHL product the route offers."""
        self.ensure_one()
        key = (self.id, self.sudo().mh_dhl_environment, json.dumps(rate_request, sort_keys=True, default=str))
        now = time.time()
        cached = _DHL_CACHE.get(key)
        if cached and now - cached[0] < _DHL_CACHE_TTL:
            return cached[1]
        frm, to = rate_request.get("from") or {}, rate_request.get("to") or {}
        abroad = (to.get("countryCode") or "").upper() != (frm.get("countryCode") or "CA").upper()
        payload = {
            "customerDetails": {"shipperDetails": self._mh_dhl_place(frm), "receiverDetails": self._mh_dhl_place(to)},
            "accounts": [{"typeCode": "shipper", "number": self._mh_dhl_account_number()}],
            "plannedShippingDateAndTime": self._mh_dhl_ship_time(),
            "unitOfMeasurement": "imperial",
            "isCustomsDeclarable": abroad,
            "nextBusinessDay": True,
            "packages": self._mh_dhl_packages(rate_request),
        }
        value, currency = self._mh_dhl_customs_value(rate_request)
        if abroad and value:
            payload["monetaryAmount"] = [{"typeCode": "declaredValue", "value": value, "currency": currency}]
        response = self._mh_dhl_call("POST", "/rates", payload)
        if response.status_code != 200:
            return [], self._mh_dhl_errors(response)
        estimates = []
        for product in self._mh_dhl_json(response).get("products") or []:
            code = product.get("productCode") or ""
            prices = product.get("totalPrice") or []
            billed = next((p for p in prices if p.get("currencyType") == "BILLC" and _num(p.get("price"))), None)
            billed = billed or next((p for p in prices if _num(p.get("price"))), None)
            if not code or not billed:
                continue
            capabilities = product.get("deliveryCapabilities") or {}
            estimates.append({
                "service_code": code,
                "service_name": _product_name(product.get("productName"), code),
                "amount": round(_num(billed.get("price")), 2),
                "currency": (billed.get("priceCurrency") or "CAD").upper(),
                "transit_days": str(capabilities.get("totalTransitDays") or ""),
                "eta": capabilities.get("estimatedDeliveryDateAndTime") or "",
            })
        result = (estimates, [])
        if estimates:
            if len(_DHL_CACHE) > _DHL_CACHE_MAX:
                _DHL_CACHE.clear()
            _DHL_CACHE[key] = (now, result)
        return result

    def _mh_dhl_direct_quotes(self, rate_request):
        self.ensure_one()
        estimates, messages = self._mh_dhl_get_rates(rate_request)
        suffix = " (DHL Test)" if self.sudo().mh_dhl_environment == "test" else ""
        quotes = [{
            "carrier_id": DHL_CARRIER_ID,
            "carrier_code": DHL_CARRIER_CODE,
            "carrier_name": "DHL Express",
            "service_code": est["service_code"],
            "service_name": est["service_name"] + suffix,
            "rate_id": DHL_DIRECT_RATE_PREFIX + est["service_code"],
            "amount": est["amount"],
            "total_with_tax": est["amount"],
            "currency": est["currency"],
            "delivery_days": est["transit_days"],
            "is_shiptime_carrier": False,
            "cutoff_time": "",
            "raw": est,
        } for est in estimates]
        return quotes, messages

    def _mh_dhl_sync_services(self, estimates):
        """The DHL Express courier and one MH Shipping service per DHL
        product. New services start ticked for the rate shop, not the website."""
        self.ensure_one()
        Carrier = self.env["mh.shipengine.carrier"].sudo().with_context(active_test=False)
        carrier = Carrier.search([("company_id", "=", self.id), ("shipengine_carrier_id", "=", DHL_CARRIER_ID)], limit=1)
        if not carrier:
            carrier = Carrier.create({
                "company_id": self.id,
                "name": "DHL Express",
                "carrier_code": DHL_CARRIER_CODE,
                "shipengine_carrier_id": DHL_CARRIER_ID,
                "include_in_rate_shop": True,
                "active": True,
            })
        Service = self.env["mh.shipengine.service"].sudo().with_context(active_test=False)
        added = []
        for est in estimates:
            if Service.search_count([("carrier_id", "=", carrier.id), ("service_code", "=", est["service_code"])]):
                continue
            Service.create({
                "company_id": self.id,
                "carrier_id": carrier.id,
                "name": est["service_name"],
                "service_code": est["service_code"],
                "carrier_code": DHL_CARRIER_CODE,
                "include_in_rate_shop": True,
                "show_on_website": False,
            })
            added.append(est["service_name"])
        return added

    # ------------------------------------------------------------------
    # labels
    # ------------------------------------------------------------------
    def _mh_dhl_route_create_shipment(self, rate_request, ref1="", ref2=""):
        product = self.env.context.get(DHL_SERVICE_CTX)
        if not product:
            raise UserError(_("Create the DHL Express label from the delivery's rate shop "
                              "(Get Rates, then Print on a DHL rate)."))
        return self._mh_dhl_create_shipment(rate_request, product, ref1=ref1, ref2=ref2)

    def _mh_dhl_create_shipment(self, rate_request, product_code, ref1="", ref2=""):
        """Buy one DHL Express shipment (a piece per box) and keep its label.
        Returns the label dict the delivery stores like any other label."""
        self.ensure_one()
        company = self.sudo()
        frm, to = rate_request.get("from") or {}, rate_request.get("to") or {}
        destination = (to.get("countryCode") or "").upper()
        if not destination or destination == (frm.get("countryCode") or "CA").upper():
            raise UserError(_("DHL Express is only set up for shipments to the USA and abroad."))
        value, currency = self._mh_dhl_customs_value(rate_request, required=True)
        weight = round(sum(max(_num(i.get("weight")), 0.1) for i in rate_request.get("lineItems") or []), 2) or 0.1
        today = fields.Date.context_today(self)
        content = {
            "packages": self._mh_dhl_packages(rate_request, refs=(ref1,)),
            "isCustomsDeclarable": True,
            "declaredValue": value,
            "declaredValueCurrency": currency,
            "description": CUSTOMS_DESCRIPTION,
            "incoterm": "DAP",
            "unitOfMeasurement": "imperial",
            "exportDeclarations": [{
                "lineItems": [{
                    "number": 1,
                    "description": CUSTOMS_DESCRIPTION,
                    "price": value,
                    "quantity": {"value": 1, "unitOfMeasurement": "PCS"},
                    "commodityCodes": [{"typeCode": "outbound", "value": CUSTOMS_HS_CODE}],
                    "exportReasonType": "permanent",
                    "manufacturerCountry": "CA",
                    "weight": {"netValue": weight, "grossValue": weight},
                }],
                "invoice": {"number": _clip(ref1, 35) or _clip(ref2, 35) or "1", "date": fields.Date.to_string(today)},
                "exportReasonType": "commercial_purpose_or_sale",
                "shipmentType": "commercial",
                "incoterm": "DAP",
            }],
        }
        payload = {
            "plannedShippingDateAndTime": self._mh_dhl_ship_time(),
            "pickup": {"isRequested": False},
            "productCode": product_code,
            "accounts": [{"typeCode": "shipper", "number": self._mh_dhl_account_number()}],
            "outputImageProperties": {
                "encodingFormat": "pdf",
                "imageOptions": [
                    {"typeCode": "label", "templateName": company.mh_dhl_label_template or "ECOM26_A6_002"},
                    {"typeCode": "invoice", "isRequested": True, "invoiceType": "commercial"},
                    {"typeCode": "waybillDoc", "isRequested": False},
                ],
                "splitTransportAndWaybillDocLabels": True,
                "allDocumentsInOneImage": False,
                "splitInvoiceAndReceipt": True,
            },
            "customerDetails": {"shipperDetails": self._mh_dhl_party(frm), "receiverDetails": self._mh_dhl_party(to)},
            "content": content,
        }
        if ref1:
            payload["customerReferences"] = [{"value": _clip(ref1, 35), "typeCode": "CU"}]
        if company.mh_dhl_paperless:
            payload["valueAddedServices"] = [{"serviceCode": "WY"}]
        if self.env.context.get(DHL_VALIDATE_CTX):
            # Dry run: DHL checks the whole shipment but creates nothing.
            response = self._mh_dhl_call("POST", "/shipments?validateDataOnly=true", payload, timeout=90)
            if response.status_code not in (200, 201):
                raise self._mh_dhl_fail(_("check"), response)
            return {"validated": True, "warnings": self._mh_dhl_json(response).get("warnings") or []}
        _logger.info("DHL ship %s to %s (%s)", product_code, destination, company.mh_dhl_environment)
        response = self._mh_dhl_call("POST", "/shipments", payload, timeout=90)
        if response.status_code not in (200, 201):
            raise self._mh_dhl_fail(_("label"), response)
        data = self._mh_dhl_json(response)
        awb = str(data.get("shipmentTrackingNumber") or "")
        if not awb:
            raise UserError(_("DHL did not return a waybill number:\n%s") % _short(response.text, 800))
        labels, invoices = [], []
        for doc in data.get("documents") or []:
            try:
                raw = base64.b64decode(doc.get("content") or "")
            except Exception:  # noqa: BLE001
                continue
            if not raw:
                continue
            kind = (doc.get("typeCode") or "").lower()
            if kind == "label":
                labels.append(raw)
            elif kind == "invoice":
                invoices.append(raw)
        if not labels:
            raise UserError(_(
                "DHL created waybill %s but sent no label. It will not be billed unless "
                "it is picked up; get rates and print again.") % awb)
        pdf = labels[0] if len(labels) == 1 else merge_pdf(labels)
        charge = next((c for c in data.get("shipmentCharges") or [] if c.get("currencyType") == "BILLC"), None)
        charge = charge or ((data.get("shipmentCharges") or [None])[0]) or {}
        if len(_DHL_LABELS) > 50:
            _DHL_LABELS.clear()
        _DHL_LABELS[awb] = pdf
        environment = company.mh_dhl_environment
        pieces = [str(p.get("trackingNumber")) for p in data.get("packages") or [] if p.get("trackingNumber")]
        stripped = {k: v for k, v in data.items() if k != "documents"}
        record = self.env["mh.dhl.shipment"].sudo().create({
            "company_id": self.id,
            "shipment_id": awb,
            "piece_numbers": ", ".join(pieces),
            "environment": environment,
            "service_code": product_code,
            "destination_country": destination,
            "total_charge": _num(charge.get("price")),
            "charge_currency": charge.get("priceCurrency") or "",
            "customs_value": value,
            "customs_currency": currency,
            "paperless": bool(company.mh_dhl_paperless),
            "order_ref": ref1,
            "picking_ref": ref2,
            "label_pdf": base64.b64encode(pdf),
            "raw_response": _short(json.dumps(stripped), 20000),
        })
        if invoices:
            record.invoice_pdf = base64.b64encode(invoices[0] if len(invoices) == 1 else merge_pdf(invoices))
        return {
            "shipId": "DHL-%s" % awb,
            "dhlShipment": awb,
            "dhlEnvironment": environment,
            "trackingNumbers": [awb],
            "labelUrl": False,
            "carrierTrackingUrl": data.get("trackingUrl") or DHL_TRACK_URL % awb,
        }

    def _mh_dhl_label_pdf(self, awb):
        self.ensure_one()
        cached = _DHL_LABELS.pop(awb, None)
        if cached:
            return cached
        record = self.env["mh.dhl.shipment"].sudo().search([("shipment_id", "=", awb)], limit=1)
        return base64.b64decode(record.label_pdf) if record and record.label_pdf else b""

    def _mh_dhl_void(self, awb):
        """The MyDHL API cannot void a shipment: mark it voided here."""
        self.ensure_one()
        record = self.env["mh.dhl.shipment"].sudo().search([("shipment_id", "=", awb)], limit=1)
        if record:
            record.state = "voided"
        return _("waybill %s voided in Odoo. DHL has no void: do not hand the label to DHL, "
                 "and it is not billed") % awb

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def action_mh_dhl_test_connection(self):
        """Rate a 5 lb box to Lancaster PA and to London UK; set up the DHL
        Express services for the products that come back."""
        self.ensure_one()
        self._mh_dhl_account_number()
        lines, found = [], {}
        for label, to in (
            ("Lancaster PA", {"companyName": "Rate Test", "attention": "Rate Test", "streetAddress": "50 N Duke St",
                              "city": "Lancaster", "state": "PA", "countryCode": "US", "postalCode": "17602",
                              "phone": "7175550100"}),
            ("London UK", {"companyName": "Rate Test", "attention": "Rate Test", "streetAddress": "10 Downing St",
                           "city": "London", "countryCode": "GB", "postalCode": "SW1A 2AA", "phone": "+442079250918"}),
        ):
            rate_request = {
                "from": self._mh_shiptime_address(self.partner_id),
                "to": to,
                "lineItems": [{"weight": 5.0, "length": 12, "width": 10, "height": 6}],
                "customsInvoice": {"currency": "CAD", "invoiceItems": [{"unitPrice": 10000, "quantity": 1}]},
            }
            _DHL_CACHE.clear()
            estimates, messages = self._mh_dhl_get_rates(rate_request)
            if estimates:
                lines.append("%s: %s" % (label, ", ".join(
                    "%s %.2f %s" % (e["service_name"], e["amount"], e["currency"]) for e in estimates)))
                for est in estimates:
                    found.setdefault(est["service_code"], est)
            else:
                lines.append("%s: no rates (%s)" % (label, "; ".join(messages) or "-"))
        if not found:
            raise UserError("\n".join(lines))
        added = self._mh_dhl_sync_services(list(found.values()))
        if added:
            lines.append(_("Added to the rate shop: %s") % ", ".join(added))
        env = dict(ENVIRONMENTS).get(self.sudo().mh_dhl_environment)
        return _notify(_("DHL Express Connected (%s) - 5 lb box") % env, " | ".join(lines), sticky=True)


class MhDhlShipment(models.Model):
    _name = "mh.dhl.shipment"
    _description = "DHL Express Shipment"
    _order = "id desc"
    _rec_name = "shipment_id"

    company_id = fields.Many2one("res.company", required=True, index=True)
    shipment_id = fields.Char(required=True, index=True, string="Waybill #")
    piece_numbers = fields.Char(string="Piece IDs")
    environment = fields.Selection(ENVIRONMENTS)
    service_code = fields.Char(string="Product")
    destination_country = fields.Char(string="To")
    total_charge = fields.Float(string="Charge")
    charge_currency = fields.Char(string="Currency")
    customs_value = fields.Float()
    customs_currency = fields.Char()
    paperless = fields.Boolean(string="Paperless Trade")
    order_ref = fields.Char(string="Order")
    picking_ref = fields.Char(string="Delivery")
    state = fields.Selection([("created", "Created"), ("voided", "Voided")], default="created", required=True, index=True)
    label_pdf = fields.Binary(attachment=True)
    invoice_pdf = fields.Binary(string="Commercial Invoice", attachment=True)
    raw_response = fields.Text(string="DHL Response")

    def action_open_invoice(self):
        self.ensure_one()
        if not self.invoice_pdf:
            raise UserError(_("DHL sent no commercial invoice for this shipment."))
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/mh.dhl.shipment/%s/invoice_pdf/DHL-Invoice-%s.pdf?download=false" % (self.id, self.shipment_id),
            "target": "new",
        }
