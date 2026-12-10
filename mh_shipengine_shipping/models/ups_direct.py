"""UPS straight from UPS (UPS Developer Kit REST APIs, OAuth client credentials).

The UPS app's Client ID / Secret get a Bearer token (POST
/security/v1/oauth/token, HTTP Basic, x-merchant-id = the shipper number).
Test uses the Customer Integration Environment (wwwcie.ups.com: nothing is
billed or picked up); Production uses onlinetools.ups.com.

When UPS's "Connect via" is Direct (models/direct_couriers.py), for every
shipment from Canada (domestic, US and international):

* Rates: every rate lookup (rate shop and website checkout) drops ShipTime's
  UPS quotes and adds UPS's own prices (Rating "Shop", negotiated rates when
  the account has them, all boxes in one request).
* Labels: a UPS rate printed from the rate shop is bought from UPS (Shipping
  API, one shipment with a package per box). UPS sends a GIF label per box;
  they are cropped and turned into one 4x6 PDF. The delivery keeps it as
  'UPS-<shipment identification number>'.
* US / international: one lump-sum commercial invoice line (HS 4201, made in
  Canada, the order's goods value from the rate request's customsInvoice),
  sent with the shipment as a UPS paperless invoice. The invoice PDF UPS
  returns is kept on the shipment record.
* Collect: "Print Collect Label" bills the customer's own UPS account (Bill
  Receiver, with the delivery postal code).
* Void: Void Shipment API. UPS has no manifest: shipments go to UPS when the
  driver scans them.

Each direct quote reuses the ShipTime UPS service with the same UPS service
code (11 Standard, 07 Express, ...) so Rate Shop / Website ticks and handling
charges keep working. Names follow UPS's Canadian service names.

The label hooks are wired in from wizards/ups_direct_wizard.py, which loads
after wizards/shiptime_quote_ship.py.
"""

import base64
import io
import json
import logging
import re
import time
import uuid

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .direct_couriers import UPS_URLS, _notify, _short

_logger = logging.getLogger(__name__)

UPS_API_VERSION = "v2409"
UPS_SERVICES = {  # UPS service codes for shipments from Canada
    "01": "UPS Express",
    "02": "UPS Expedited",
    "07": "UPS Worldwide Express",
    "08": "UPS Worldwide Expedited",
    "11": "UPS Standard",
    "12": "UPS 3 Day Select",
    "13": "UPS Express Saver",
    "14": "UPS Express Early",
    "54": "UPS Worldwide Express Plus",
    "65": "UPS Worldwide Saver",
}
UPS_DIRECT_RATE_PREFIX = "ups-direct:"
UPS_SERVICE_CTX = "mh_ups_service_code"
UPS_BILL_TO_CTX = "mh_ups_collect_account"
_UPS_TOKENS = {}  # (company id, environment, client id) -> (token, expires at)
_UPS_CACHE = {}
_UPS_CACHE_TTL = 300
_UPS_CACHE_MAX = 200
_UPS_LABELS = {}  # shipment id -> label PDF, between buying and storing it


def _clip(value, length):
    return (value or "").strip()[:length]


def _postal(value, country):
    value = (value or "").upper()
    if country in ("CA", "US"):
        return re.sub(r"[^A-Z0-9-]", "", value)[:10]
    return _clip(value, 9)


def _phone(value, fallback="5555550100"):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits[:15] if len(digits) >= 7 else fallback


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _num(value):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _gif_to_pdf(images):
    """UPS GIF labels (landscape, 4x6 label in the left 1200x800 px, with a
    strip of instructions on the right) -> one portrait 4x6 PDF."""
    from PIL import Image

    pages = []
    for raw in images:
        image = Image.open(io.BytesIO(raw))
        image = image.convert("L")
        if image.width > image.height:
            label_width = min(image.width, int(image.height * 1.5))
            image = image.crop((0, 0, label_width, image.height)).rotate(-90, expand=True)
        pages.append(image)
    if not pages:
        return b""
    out = io.BytesIO()
    dpi = max(pages[0].height / 6.0, 72.0)
    pages[0].save(out, format="PDF", resolution=dpi, save_all=True, append_images=pages[1:])
    return out.getvalue()


class ResCompanyUpsDirect(models.Model):
    _inherit = "res.company"

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def _mh_ups_direct_active(self):
        self.ensure_one()
        company = self.sudo()
        return bool(
            company.mh_ups_connect_via == "direct"
            and company.mh_ups_client_id
            and company.mh_ups_client_secret
            and company.mh_ups_account
        )

    def _mh_ups_base(self):
        return UPS_URLS[self.sudo().mh_ups_environment or "test"]

    def _mh_ups_shipper(self):
        number = re.sub(r"\s", "", self.sudo().mh_ups_account or "").upper()
        if not number:
            raise UserError(_("Enter the UPS Account # (shipper number) on the Courier Connections tab first."))
        return number

    def _mh_ups_bearer(self, force=False):
        """OAuth client-credentials token, kept until shortly before it expires."""
        self.ensure_one()
        company = self.sudo()
        client_id = (company.mh_ups_client_id or "").strip()
        secret = (company.mh_ups_client_secret or "").strip()
        if not (client_id and secret):
            raise UserError(_("Enter the UPS Client ID and Client Secret first."))
        key = (self.id, company.mh_ups_environment, client_id)
        cached = _UPS_TOKENS.get(key)
        if cached and not force and cached[1] > time.time() + 60:
            return cached[0]
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        if company.mh_ups_account:
            headers["x-merchant-id"] = self._mh_ups_shipper()
        try:
            response = requests.post(
                "%s/security/v1/oauth/token" % self._mh_ups_base(),
                data={"grant_type": "client_credentials"}, auth=(client_id, secret),
                headers=headers, timeout=30)
        except requests.RequestException as err:
            raise UserError(_("Could not reach UPS: %s") % err)
        if response.status_code != 200:
            raise UserError(_("UPS refused the Client ID / Secret (HTTP %(s)s):\n%(t)s") % {
                "s": response.status_code, "t": _short(response.text)})
        data = response.json()
        token = data.get("access_token")
        if not token:
            raise UserError(_("UPS answered without an access token."))
        _UPS_TOKENS[key] = (token, time.time() + float(data.get("expires_in") or 3600))
        return token

    def _mh_ups_call(self, method, path, payload=None, timeout=60):
        """One API call with the Bearer token; a 401 gets one fresh token."""
        self.ensure_one()
        response = None
        for attempt in range(2):
            headers = {
                "Authorization": "Bearer %s" % self._mh_ups_bearer(force=bool(attempt)),
                "Accept": "application/json",
                "transId": uuid.uuid4().hex[:32],
                "transactionSrc": "Odoo",
            }
            if payload is not None:
                headers["Content-Type"] = "application/json"
            try:
                response = requests.request(
                    method, self._mh_ups_base() + path, headers=headers, timeout=timeout,
                    data=json.dumps(payload) if payload is not None else None)
            except requests.RequestException as err:
                raise UserError(_("Could not reach UPS: %s") % err)
            if response.status_code != 401:
                break
        return response

    @staticmethod
    def _mh_ups_json(response):
        try:
            return response.json()
        except ValueError:
            return {}

    def _mh_ups_errors(self, response):
        data = self._mh_ups_json(response)
        errors = ((data.get("response") or {}).get("errors") if isinstance(data, dict) else None) or []
        lines = ["UPS %s: %s" % (e.get("code") or "", e.get("message") or "") for e in errors if isinstance(e, dict)]
        return lines or [_short(response.text)]

    def _mh_ups_fail(self, what, response):
        return UserError(_("UPS %(what)s failed (HTTP %(s)s):\n%(d)s") % {
            "what": what, "s": response.status_code, "d": "\n".join(self._mh_ups_errors(response))})

    # ------------------------------------------------------------------
    # request building
    # ------------------------------------------------------------------
    def _mh_ups_address(self, address):
        country = (address.get("countryCode") or "CA").upper()
        lines = [_clip(address.get("streetAddress"), 35) or "-"]
        if address.get("streetAddress2"):
            lines.append(_clip(address.get("streetAddress2"), 35))
        out = {
            "AddressLine": lines,
            "City": _clip(address.get("city"), 30),
            "CountryCode": country,
        }
        if address.get("postalCode"):
            out["PostalCode"] = _postal(address.get("postalCode"), country)
        if address.get("state"):
            out["StateProvinceCode"] = _clip(address.get("state"), 2 if country in ("CA", "US") else 5).upper()
        return out

    def _mh_ups_party(self, address, shipper=False):
        name = _clip(address.get("companyName") or address.get("attention") or "Receiver", 35)
        party = {
            "Name": name,
            "AttentionName": _clip(address.get("attention") or name, 35),
            "Phone": {"Number": _phone(address.get("phone") or self.partner_id.phone)},
            "Address": self._mh_ups_address(address),
        }
        if shipper:
            party["ShipperNumber"] = self._mh_ups_shipper()
        if address.get("email") and not shipper:
            party["EMailAddress"] = _clip(address.get("email"), 50)
        return party

    @staticmethod
    def _mh_ups_packages(rate_request, kind="Packaging", refs=()):
        packages = []
        for item in rate_request.get("lineItems") or [{"weight": 1.0}]:
            dims = sorted((max(round(float(item.get(k) or 1.0), 1), 1.0) for k in ("length", "width", "height")),
                          reverse=True)
            package = {
                kind: {"Code": "02", "Description": "Package"},
                "Dimensions": {
                    "UnitOfMeasurement": {"Code": "IN"},
                    "Length": "%g" % dims[0], "Width": "%g" % dims[1], "Height": "%g" % dims[2],
                },
                "PackageWeight": {
                    "UnitOfMeasurement": {"Code": "LBS"},
                    "Weight": "%g" % max(round(float(item.get("weight") or 0.0), 1), 0.1),
                },
            }
            references = [{"Value": _clip(r, 35)} for r in refs if r]
            if references:
                package["ReferenceNumber"] = references
            packages.append(package)
        return packages

    # ------------------------------------------------------------------
    # rates
    # ------------------------------------------------------------------
    def _mh_ups_get_rates(self, rate_request):
        """(estimates, messages) for every UPS service the route offers."""
        self.ensure_one()
        key = (self.id, self.sudo().mh_ups_environment, json.dumps(rate_request, sort_keys=True, default=str))
        now = time.time()
        cached = _UPS_CACHE.get(key)
        if cached and now - cached[0] < _UPS_CACHE_TTL:
            return cached[1]
        frm, to = rate_request.get("from") or {}, rate_request.get("to") or {}
        shipment = {
            "Shipper": self._mh_ups_party(frm, shipper=True),
            "ShipFrom": self._mh_ups_party(frm),
            "ShipTo": self._mh_ups_party(to),
            "PaymentDetails": {"ShipmentCharge": [{"Type": "01", "BillShipper": {"AccountNumber": self._mh_ups_shipper()}}]},
            "ShipmentRatingOptions": {"NegotiatedRatesIndicator": "Y"},
            "Package": self._mh_ups_packages(rate_request, kind="PackagingType"),
        }
        payload = {"RateRequest": {"Request": {"RequestOption": "Shop"}, "Shipment": shipment}}
        response = self._mh_ups_call("POST", "/api/rating/%s/Shop" % UPS_API_VERSION, payload)
        if response.status_code != 200:
            return [], self._mh_ups_errors(response)
        rated = _as_list((self._mh_ups_json(response).get("RateResponse") or {}).get("RatedShipment"))
        estimates = []
        for item in rated:
            code = str((item.get("Service") or {}).get("Code") or "")
            negotiated = ((item.get("NegotiatedRateCharges") or {}).get("TotalCharge") or {}).get("MonetaryValue")
            published = (item.get("TotalCharges") or {}).get("MonetaryValue")
            amount = _num(negotiated) or _num(published)
            if not code or not amount:
                continue
            taxes = sum(_num((t or {}).get("MonetaryValue")) for t in _as_list(
                (item.get("NegotiatedRateCharges") or {}).get("TaxCharges") or item.get("TaxCharges")))
            days = ((item.get("GuaranteedDelivery") or {}).get("BusinessDaysInTransit")) or ""
            estimates.append({
                "service_code": code,
                "service_name": UPS_SERVICES.get(code, "UPS %s" % code),
                "amount": round(amount, 2),
                "total_with_tax": round(amount + taxes, 2),
                "transit_days": str(days),
                "negotiated": bool(_num(negotiated)),
            })
        result = (estimates, [])
        if estimates:
            if len(_UPS_CACHE) > _UPS_CACHE_MAX:
                _UPS_CACHE.clear()
            _UPS_CACHE[key] = (now, result)
        return result

    def _mh_ups_shiptime_services(self):
        """{service code: shiptime carrier id} for UPS."""
        self.ensure_one()
        found = {}
        services = self.sudo().mh_shipengine_service_ids.filtered(
            lambda s: s.active and (s.carrier_code or "").startswith("ups"))
        for service in services:
            if (service.service_code or "") in UPS_SERVICES:
                found.setdefault(service.service_code, service.carrier_id.shipengine_carrier_id or "")
        return found

    def _mh_ups_direct_quotes(self, rate_request):
        self.ensure_one()
        estimates, messages = self._mh_ups_get_rates(rate_request)
        services = self._mh_ups_shiptime_services()
        carrier_ids = [v for v in services.values() if v]
        fallback_carrier = carrier_ids[0] if carrier_ids else "ups_direct"
        suffix = " (UPS Test)" if self.sudo().mh_ups_environment == "test" else ""
        quotes = []
        for est in estimates:
            quotes.append({
                "carrier_id": services.get(est["service_code"]) or fallback_carrier,
                "carrier_code": "ups",
                "carrier_name": "UPS",
                "service_code": est["service_code"],
                "service_name": est["service_name"] + suffix,
                "rate_id": UPS_DIRECT_RATE_PREFIX + est["service_code"],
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
        if not self._mh_ups_direct_active():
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
        quotes = [q for q in quotes if not (q.get("carrier_code") or "").startswith("ups")]
        try:
            ups_quotes, ups_messages = self._mh_ups_direct_quotes(rate_request)
        except UserError as exc:
            ups_quotes, ups_messages = [], [str(exc)]
        except Exception as exc:  # noqa: BLE001 - never lose the other couriers over UPS
            _logger.exception("UPS direct rating failed")
            ups_quotes, ups_messages = [], ["UPS: %s" % exc]
        if other_error and not ups_quotes:
            raise other_error
        return quotes + ups_quotes, list(messages) + list(ups_messages)

    # ------------------------------------------------------------------
    # labels
    # ------------------------------------------------------------------
    def _mh_ups_is_ups_label(self, carrier_id, service_id):
        if not self._mh_ups_direct_active():
            return False
        carrier = str(carrier_id or "")
        ids = {v for v in self._mh_ups_shiptime_services().values() if v}
        return (carrier in ids or carrier == "ups_direct") and str(service_id or "") in UPS_SERVICES

    def _mh_ups_route_create_shipment(self, rate_request, ref1="", ref2=""):
        service = self.env.context.get(UPS_SERVICE_CTX)
        if not service:
            raise UserError(_(
                "UPS is set to Direct. Create this label from the delivery's "
                "rate shop (Get Rates, then Print Label on a UPS rate)."))
        return self._mh_ups_create_shipment(
            rate_request, service, ref1=ref1, ref2=ref2,
            collect=self.env.context.get(UPS_BILL_TO_CTX) or "")

    def _mh_ups_check_labels_allowed(self):
        """Test (CIE) labels are free; only Production honours 'Rates only -
        block label purchase'."""
        if self.sudo().mh_ups_environment == "production":
            self.with_context(**{UPS_SERVICE_CTX: False})._mh_shiptime_check_labels_allowed()

    def _mh_ups_customs_value(self, rate_request):
        """(value, currency) of the order's goods for the commercial invoice."""
        invoice = rate_request.get("customsInvoice") or {}
        item = (invoice.get("invoiceItems") or [{}])[0]
        value = float(item.get("unitPrice") or 0) / 100.0 * float(item.get("quantity") or 1)
        if not value:
            raise UserError(_(
                "No customs value for this shipment: make the label from the delivery of a "
                "sales order (the goods on the order are the customs value)."))
        return round(value, 2), (invoice.get("currency") or "CAD").upper()

    def _mh_ups_international_forms(self, rate_request, ref1=""):
        value, currency = self._mh_ups_customs_value(rate_request)
        to = rate_request.get("to") or {}
        return {
            "FormType": ["01"],
            "InvoiceNumber": _clip(ref1, 35) or None,
            "InvoiceDate": fields.Date.context_today(self).strftime("%Y%m%d"),
            "ReasonForExport": "SALE",
            "CurrencyCode": currency,
            "Product": [{
                "Description": ["Harness, saddlery and leads"],
                "Unit": {"Number": "1", "Value": "%.2f" % value, "UnitOfMeasurement": {"Code": "PCS"}},
                "CommodityCode": "420100",
                "OriginCountryCode": "CA",
            }],
            "Contacts": {"SoldTo": self._mh_ups_party(to)},
        }, value, currency

    def _mh_ups_create_shipment(self, rate_request, service_code, ref1="", ref2="", collect=""):
        """Buy one UPS shipment (a package per box) and keep its labels.
        Returns a ShipTime-shaped dict so the delivery stores it like any
        other label."""
        self.ensure_one()
        self._mh_ups_check_labels_allowed()
        frm, to = rate_request.get("from") or {}, rate_request.get("to") or {}
        destination = (to.get("countryCode") or "CA").upper()
        if collect:
            charge = {"Type": "01", "BillReceiver": {
                "AccountNumber": collect,
                "Address": {"PostalCode": _postal(to.get("postalCode"), destination), "CountryCode": destination}}}
        else:
            charge = {"Type": "01", "BillShipper": {"AccountNumber": self._mh_ups_shipper()}}
        shipment = {
            "Description": "Harness, saddlery and leads",
            "Shipper": self._mh_ups_party(frm, shipper=True),
            "ShipFrom": self._mh_ups_party(frm),
            "ShipTo": self._mh_ups_party(to),
            "PaymentInformation": {"ShipmentCharge": [charge]},
            "Service": {"Code": service_code, "Description": UPS_SERVICES.get(service_code, "")},
            "ShipmentRatingOptions": {"NegotiatedRatesIndicator": "Y"},
            "Package": self._mh_ups_packages(rate_request, kind="Packaging", refs=(ref1, ref2)),
        }
        customs_value, customs_currency = 0.0, ""
        if destination != "CA":
            forms, customs_value, customs_currency = self._mh_ups_international_forms(rate_request, ref1=ref1)
            if not forms.get("InvoiceNumber"):
                forms.pop("InvoiceNumber")
            shipment["ShipmentServiceOptions"] = {"InternationalForms": forms}
        payload = {"ShipmentRequest": {
            "Request": {"RequestOption": "nonvalidate"},
            "Shipment": shipment,
            "LabelSpecification": {"LabelImageFormat": {"Code": "GIF"}, "HTTPUserAgent": "Mozilla/4.5"},
        }}
        _logger.info("UPS ship %s to %s (%s)", service_code, destination, self.sudo().mh_ups_environment)
        response = self._mh_ups_call("POST", "/api/shipments/%s/ship" % UPS_API_VERSION, payload, timeout=90)
        if response.status_code != 200:
            raise self._mh_ups_fail(_("label"), response)
        data = self._mh_ups_json(response)
        results = ((data.get("ShipmentResponse") or {}).get("ShipmentResults")) or {}
        shipment_id = str(results.get("ShipmentIdentificationNumber") or "")
        if not shipment_id:
            raise UserError(_("UPS did not return a shipment number:\n%s") % _short(response.text, 800))
        pins, images = [], []
        for package in _as_list(results.get("PackageResults")):
            if package.get("TrackingNumber"):
                pins.append(str(package["TrackingNumber"]))
            graphic = ((package.get("ShippingLabel") or {}).get("GraphicImage")) or ""
            if graphic:
                images.append(base64.b64decode(graphic))
        try:
            pdf = _gif_to_pdf(images)
            if not pdf:
                raise UserError(_("UPS sent no label image."))
        except Exception as exc:
            try:
                self._mh_ups_void_call(shipment_id)
            except Exception:  # noqa: BLE001
                _logger.exception("UPS: could not void %s after a failed label", shipment_id)
            raise UserError(_("UPS created shipment %(id)s but its label could not be read, so it was voided.\n%(e)s") % {
                "id": shipment_id, "e": exc})
        invoice_pdf = b""
        form_image = (((results.get("Form") or {}).get("Image")) or {}).get("GraphicImage")
        if form_image:
            try:
                invoice_pdf = base64.b64decode(form_image)
            except Exception:  # noqa: BLE001
                invoice_pdf = b""
        charges = results.get("NegotiatedRateCharges") or results.get("ShipmentCharges") or {}
        total = _num(((charges.get("TotalCharge") or charges.get("TotalCharges")) or {}).get("MonetaryValue"))
        if len(_UPS_LABELS) > 50:
            _UPS_LABELS.clear()
        _UPS_LABELS[shipment_id] = pdf
        environment = self.sudo().mh_ups_environment
        record = self.env["mh.ups.shipment"].sudo().create({
            "company_id": self.id,
            "shipment_id": shipment_id,
            "tracking_numbers": ", ".join(pins),
            "environment": environment,
            "service_code": service_code,
            "destination_country": destination,
            "collect_account": collect,
            "total_charge": total,
            "customs_value": customs_value,
            "customs_currency": customs_currency,
            "order_ref": ref1,
            "picking_ref": ref2,
            "label_pdf": base64.b64encode(pdf),
            "raw_response": _short(json.dumps(self._mh_ups_strip_images(data)), 20000),
        })
        if invoice_pdf:
            record.invoice_pdf = base64.b64encode(invoice_pdf)
        return {
            "shipId": "UPS-%s" % shipment_id,
            "upsShipment": shipment_id,
            "upsEnvironment": environment,
            "trackingNumbers": pins or [shipment_id],
            "labelUrl": False,
            "carrierTrackingUrl": "https://www.ups.com/track?tracknum=%s" % (pins[0] if pins else shipment_id),
        }

    @staticmethod
    def _mh_ups_strip_images(data):
        """The response without base64 images (kept short on the record)."""
        def strip(node):
            if isinstance(node, dict):
                return {k: ("<image>" if k in ("GraphicImage", "HTMLImage") else strip(v)) for k, v in node.items()}
            if isinstance(node, list):
                return [strip(v) for v in node]
            return node
        return strip(data)

    def _mh_ups_label_pdf(self, shipment_id):
        self.ensure_one()
        cached = _UPS_LABELS.pop(shipment_id, None)
        if cached:
            return cached
        record = self.env["mh.ups.shipment"].sudo().search([("shipment_id", "=", shipment_id)], limit=1)
        return base64.b64decode(record.label_pdf) if record and record.label_pdf else b""

    def _mh_ups_void_call(self, shipment_id):
        response = self._mh_ups_call("DELETE", "/api/shipments/%s/void/cancel/%s" % (UPS_API_VERSION, shipment_id))
        if response.status_code != 200:
            raise self._mh_ups_fail(_("void of %s") % shipment_id, response)

    def _mh_ups_void(self, shipment_id):
        self.ensure_one()
        record = self.env["mh.ups.shipment"].sudo().search([("shipment_id", "=", shipment_id)], limit=1)
        note = _("%s voided") % shipment_id
        try:
            self._mh_ups_void_call(shipment_id)
        except UserError as exc:
            # UPS's test environment (CIE) hands out the placeholder number
            # 1ZXXXXXXXXXXXXXXXX, which it cannot void afterwards (190102).
            # Nothing was bought, so the test label is simply cleared.
            test = (record.environment if record else self.sudo().mh_ups_environment) == "test"
            if not (test and "190102" in str(exc)):
                raise
            note = _("%s cleared (UPS test shipment - nothing to void at UPS)") % shipment_id
        if record:
            record.state = "voided"
        return note

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def action_mh_ups_test_connection(self):
        """Get a token, then price a box."""
        self.ensure_one()
        self._mh_ups_bearer(force=True)
        if not self.sudo().mh_ups_account:
            return _notify(_("UPS Connected"), _("The Client ID / Secret work. Enter the UPS Account # to test rates."))
        return self.action_mh_ups_test_rate()

    def action_mh_ups_test_rate(self):
        """Rate a 5 lb box from the company to Montreal QC and to Lancaster PA."""
        self.ensure_one()
        lines = []
        for label, to in (
            ("Montreal QC", {"companyName": "Rate Test", "attention": "Rate Test",
                            "streetAddress": "275 Notre-Dame St E", "city": "Montreal",
                            "state": "QC", "countryCode": "CA", "postalCode": "H2Y 1C6", "phone": "5145550100"}),
            ("Lancaster PA", {"companyName": "Rate Test", "attention": "Rate Test",
                              "streetAddress": "50 N Duke St", "city": "Lancaster",
                              "state": "PA", "countryCode": "US", "postalCode": "17602", "phone": "7175550100"}),
        ):
            rate_request = {
                "from": self._mh_shiptime_address(self.partner_id),
                "to": to,
                "lineItems": [{"weight": 5.0, "length": 12, "width": 10, "height": 6}],
            }
            _UPS_CACHE.clear()
            estimates, messages = self._mh_ups_get_rates(rate_request)
            if estimates:
                lines.append("%s: %s" % (label, ", ".join(
                    "%s %.2f%s" % (e["service_name"], e["amount"], "" if e["negotiated"] else " (list)")
                    for e in estimates)))
            else:
                lines.append("%s: no rates (%s)" % (label, "; ".join(messages) or "-"))
        env = dict(self._fields["mh_ups_environment"].selection).get(self.sudo().mh_ups_environment)
        return _notify(_("UPS Connected (%s) - 5 lb box") % env, " | ".join(lines), sticky=True)


class MhUpsShipment(models.Model):
    _name = "mh.ups.shipment"
    _description = "UPS Direct Shipment"
    _order = "id desc"
    _rec_name = "shipment_id"

    company_id = fields.Many2one("res.company", required=True, index=True)
    shipment_id = fields.Char(required=True, index=True, string="UPS Shipment #")
    tracking_numbers = fields.Char(string="Tracking #")
    environment = fields.Selection([("test", "Test"), ("production", "Production")])
    service_code = fields.Char(string="Service")
    service_name = fields.Char(compute="_compute_service_name")
    destination_country = fields.Char(string="To")
    collect_account = fields.Char(string="Collect Account")
    total_charge = fields.Float(string="Charge")
    customs_value = fields.Float()
    customs_currency = fields.Char()
    order_ref = fields.Char(string="Order")
    picking_ref = fields.Char(string="Delivery")
    state = fields.Selection([("created", "Created"), ("voided", "Voided")], default="created", required=True, index=True)
    label_pdf = fields.Binary(attachment=True)
    invoice_pdf = fields.Binary(string="Commercial Invoice", attachment=True)
    raw_response = fields.Text(string="UPS Response")

    @api.depends("service_code")
    def _compute_service_name(self):
        for record in self:
            record.service_name = UPS_SERVICES.get(record.service_code or "", record.service_code or "")

    def action_open_invoice(self):
        self.ensure_one()
        if not self.invoice_pdf:
            raise UserError(_("UPS sent no commercial invoice for this shipment."))
        return {
            "type": "ir.actions.act_url",
            "url": "/web/content/mh.ups.shipment/%s/invoice_pdf/UPS-Invoice-%s.pdf?download=false" % (self.id, self.shipment_id),
            "target": "new",
        }
