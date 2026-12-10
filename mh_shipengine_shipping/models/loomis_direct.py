"""Loomis Express straight from Loomis (LShip Web Services v1.10, SOAP 1.2).

Loomis issues sandbox credentials (user id, password, shipper #) on request
from servicedesk@loomis-express.com. Live credentials and live URLs only come
after LiveCycle certification (test cases, label samples, a manifest PDF), so
Production needs the two live URLs from Loomis's confirmation letter entered
on the Courier Connections tab.

When Loomis's "Connect via" is Direct (models/direct_couriers.py), for a
shipment inside Canada (Loomis's web services are domestic only):

* Rates: every rate lookup (rate shop and website checkout) drops ShipTime's
  Loomis quotes and adds Loomis's own prices (USSRatingService getRates,
  service_type ALL, every box in one request).
* Labels: a Loomis rate printed from the rate shop is bought from Loomis
  (USSBusinessService processShipment) and its 4x6 label fetched with
  getLabelsAdvancedV2 (PNG, 300 dpi, one per box, turned into one PDF). The
  delivery keeps it as 'LOOMIS-<shipment id>'. "Print Collect Label" bills it
  to the customer's own Loomis account (collect_shipper_num).
* Void: voidShipment - Loomis only voids shipments not yet closed by
  endOfDay.
* End of day: Loomis has no tracking or billing until endOfDay is sent.
  Every weekday after the cut-off (default 4:45 pm Eastern) a scheduled
  action closes the day, keeps Loomis's manifest PDF under Inventory >
  Configuration > Loomis Manifests (print two: one for the driver), and marks
  the shipments. "Close Day Now" on the Courier Connections tab does it at
  once.

Each direct quote reuses the ShipTime Loomis service with the same code (DD
Ground, DE 18:00, DN 12:00, D9 9:00) so Allowed Rate Shop / Website ticks and
handling charges keep working.

Element order follows the WSDL (alphabetical), as in Loomis's SoapUI samples.
The label hooks are wired in from wizards/loomis_direct_wizard.py, which
loads after wizards/shiptime_quote_ship.py.
"""

import base64
import io
import logging
import re
import time
from datetime import datetime, timedelta
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import pytz
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .direct_couriers import _notify, _short

_logger = logging.getLogger(__name__)

LOOMIS_SANDBOX = {
    "business": "https://sandbox.loomis-express.com/axis2/services/USSBusinessService.USSBusinessServiceHttpsSoap12Endpoint/",
    "rating": "https://sandbox.loomis-express.com/axis2/services/USSRatingService.USSRatingServiceHttpsSoap12Endpoint/",
}
NS = {
    "business": ("http://ws.business.uss.transforce.ca", "http://ws.business.uss.transforce.ca/xsd"),
    "rating": ("http://ws.rating.uss.transforce.ca", "http://ws.rating.uss.transforce.ca/xsd"),
}
DTO_NS = "http://dto.uss.transforce.ca/xsd"
SOAP12 = "http://www.w3.org/2003/05/soap-envelope"

LOOMIS_SERVICES = {
    "DD": "Loomis Ground",
    "DE": "Loomis Express 18:00",
    "DN": "Loomis Express 12:00",
    "D9": "Loomis Express 9:00",
}
LOOMIS_DIRECT_RATE_PREFIX = "loomis-direct:"
LOOMIS_SERVICE_CTX = "mh_loomis_service_code"
LOOMIS_BILL_TO_CTX = "mh_loomis_collect_account"
LOOMIS_TZ = "America/Toronto"
_LOOMIS_CACHE = {}
_LOOMIS_CACHE_TTL = 300
_LOOMIS_CACHE_MAX = 200
_LOOMIS_LABELS = {}  # shipment id -> label PDF, between buying and storing it


def _x(value):
    return escape(str(value if value is not None else ""))


def _clip(value, length):
    return (value or "").strip()[:length]


def _postal(value):
    return re.sub(r"\s+", "", (value or "").upper())[:6]


def _digits_phone(value, fallback="5555550100"):
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits[:10] if len(digits) >= 10 else fallback


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _iter(node, name):
    return [n for n in node.iter() if _local(n.tag) == name]


def _text(node, name, default=""):
    for child in node:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return default


def _pairs(node, name):
    """{NAME: value} from name/value arrays (shipment_info_num, ...) directly
    under node."""
    found = {}
    for child in node:
        if _local(child.tag) == name:
            key, value = _text(child, "name").upper(), _text(child, "value")
            if key:
                found[key] = value
    return found


def _float(value):
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _png_to_pdf(images):
    """Loomis PNG labels (1200x1800, 300 dpi) -> one 4x6 PDF."""
    from PIL import Image

    pages = []
    for raw in images:
        image = Image.open(io.BytesIO(raw))
        if image.mode not in ("L", "RGB"):
            image = image.convert("RGB" if image.mode in ("RGBA", "P") else "L")
        if image.width > image.height:
            image = image.rotate(90, expand=True)
        pages.append(image)
    if not pages:
        return b""
    out = io.BytesIO()
    pages[0].save(out, format="PDF", resolution=300.0, save_all=True, append_images=pages[1:])
    return out.getvalue()


class ResCompanyLoomisDirect(models.Model):
    _inherit = "res.company"

    mh_loomis_business_url = fields.Char(
        string="Loomis Live Business URL", copy=False, groups="base.group_system",
        help="Production only: the live USSBusinessService (SOAP 1.2) URL from Loomis's "
        "certification letter. Test uses the Loomis sandbox.")
    mh_loomis_rating_url = fields.Char(
        string="Loomis Live Rating URL", copy=False, groups="base.group_system",
        help="Production only: the live USSRatingService (SOAP 1.2) URL from Loomis's "
        "certification letter.")
    mh_loomis_auto_close = fields.Boolean(
        string="Loomis: Daily End of Day", default=True,
        help="Every weekday after the cut-off time, close the day's direct Loomis shipments "
        "(endOfDay) and keep the manifest. Loomis has no tracking or billing until then.")
    mh_loomis_close_time = fields.Float(
        string="Loomis: End of Day Cut-off", default=16.75,
        help="Local time (Eastern) after which the day is closed. A label made after the "
        "cut-off, or on a weekend, is dated the next weekday.")

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def _mh_loomis_direct_active(self):
        self.ensure_one()
        company = self.sudo()
        return bool(
            company.mh_loomis_connect_via == "direct"
            and company.mh_loomis_user
            and company.mh_loomis_password
            and company.mh_loomis_account
        )

    def _mh_loomis_url(self, service):
        company = self.sudo()
        if company.mh_loomis_environment != "production":
            return LOOMIS_SANDBOX[service]
        url = (company.mh_loomis_business_url if service == "business" else company.mh_loomis_rating_url) or ""
        if not url.strip():
            raise UserError(_(
                "Loomis is on Production but the live %s URL is empty. Enter the live URLs "
                "from Loomis's certification letter on the Courier Connections tab.") % service)
        return url.strip()

    def _mh_loomis_credentials(self):
        company = self.sudo()
        user, password = (company.mh_loomis_user or "").strip(), (company.mh_loomis_password or "").strip()
        if not (user and password):
            raise UserError(_("Enter the Loomis User ID and Password on the Courier Connections tab first."))
        return user, password

    def _mh_loomis_shipper(self):
        number = (self.sudo().mh_loomis_account or "").strip().upper()
        if not number:
            raise UserError(_("Enter the Loomis Shipper # on the Courier Connections tab first."))
        return number

    def _mh_loomis_call(self, service, operation, request_xml, timeout=60, with_auth=True):
        """POST one SOAP 1.2 request. request_xml is the inside of <ws:request>
        (without user_id / password - they are added in WSDL order). Returns
        the parsed <return> element; raises on SOAP faults and Loomis errors."""
        self.ensure_one()
        ws_ns, xsd_ns = NS[service]
        if with_auth:
            user, password = self._mh_loomis_credentials()
            request_xml = request_xml.replace("{password}", "<xsd:password>%s</xsd:password>" % _x(password))
            request_xml = request_xml.replace("{user_id}", "<xsd:user_id>%s</xsd:user_id>" % _x(user))
            body = "<ws:%(op)s><ws:request>%(req)s</ws:request></ws:%(op)s>" % {"op": operation, "req": request_xml}
        else:
            body = "<ws:%s/>" % operation
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soap:Envelope xmlns:soap="%s" xmlns:ws="%s" xmlns:xsd="%s" xmlns:xsd1="%s">'
            "<soap:Header/><soap:Body>%s</soap:Body></soap:Envelope>"
        ) % (SOAP12, ws_ns, xsd_ns, DTO_NS, body)
        headers = {"Content-Type": 'application/soap+xml; charset=utf-8; action="urn:%s"' % operation}
        try:
            response = requests.post(self._mh_loomis_url(service), data=envelope.encode("utf-8"),
                                     headers=headers, timeout=timeout)
        except requests.RequestException as err:
            raise UserError(_("Could not reach Loomis: %s") % err)
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError:
            raise UserError(_("Loomis answered HTTP %(s)s:\n%(t)s") % {
                "s": response.status_code, "t": _short(response.text)})
        faults = _iter(root, "Fault")
        if faults:
            reason = " ".join(t.strip() for t in faults[0].itertext() if t.strip())
            raise UserError(_("Loomis %(op)s failed: %(r)s") % {"op": operation, "r": _short(reason, 800)})
        returns = _iter(root, "return")
        if not returns:
            raise UserError(_("Loomis %(op)s gave no answer (HTTP %(s)s):\n%(t)s") % {
                "op": operation, "s": response.status_code, "t": _short(response.text)})
        result = returns[0]
        error = " ".join(t.strip() for e in result if _local(e.tag) == "error" for t in e.itertext() if t.strip())
        if error:
            raise UserError(_("Loomis %(op)s: %(e)s") % {"op": operation, "e": _short(error, 800)})
        return result

    # ------------------------------------------------------------------
    # shipping date
    # ------------------------------------------------------------------
    def _mh_loomis_local_now(self):
        return datetime.now(pytz.timezone(LOOMIS_TZ))

    def _mh_loomis_ship_date(self):
        """Today, or the next weekday when it is a weekend or past the cut-off."""
        now = self._mh_loomis_local_now()
        day = now.date()
        if now.hour + now.minute / 60.0 >= (self.sudo().mh_loomis_close_time or 16.75):
            day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        return day

    # ------------------------------------------------------------------
    # request building (alphabetical, as in the WSDL)
    # ------------------------------------------------------------------
    @staticmethod
    def _mh_loomis_pair(kind, name, value):
        return "<xsd1:%(k)s><xsd1:name>%(n)s</xsd1:name><xsd1:value>%(v)s</xsd1:value></xsd1:%(k)s>" % {
            "k": kind, "n": name, "v": _x(value)}

    def _mh_loomis_packages(self, rate_request, ref2=""):
        xml = []
        for item in rate_request.get("lineItems") or [{"weight": 1.0}]:
            weight = min(max(round(float(item.get("weight") or 0.0), 1), 0.1), 999.9)
            dims = sorted((min(max(round(float(item.get(k) or 1.0), 1), 1.0), 999.9)
                           for k in ("length", "width", "height")), reverse=True)
            parts = [
                self._mh_loomis_pair("package_info_num", "HEIGHT", dims[2]),
                self._mh_loomis_pair("package_info_num", "LENGTH", dims[0]),
                self._mh_loomis_pair("package_info_num", "WIDTH", dims[1]),
            ]
            if ref2:
                parts.append(self._mh_loomis_pair("package_info_str", "REFERENCE", _clip(ref2, 40)))
            parts.append("<xsd1:reported_weight>%s</xsd1:reported_weight>" % weight)
            xml.append("<xsd1:packages>%s</xsd1:packages>" % "".join(parts))
        return "".join(xml)

    def _mh_loomis_shipment_xml(self, rate_request, service_type, day, ref1="", ref2="", collect=""):
        to = rate_request.get("to") or {}
        frm = rate_request.get("from") or {}
        to_name = _clip(to.get("companyName") or to.get("attention") or "Receiver", 40)
        attention = _clip(to.get("attention"), 40)
        from_name = _clip(frm.get("companyName") or self.name, 40)
        el = {}

        def add(name, value):
            if value not in (None, ""):
                el[name] = "<xsd1:%s>%s</xsd1:%s>" % (name, _x(value), name)

        add("collect_shipper_num", collect)
        add("delivery_address_line_1", _clip(to.get("streetAddress"), 40) or "-")
        add("delivery_address_line_2", _clip(to.get("streetAddress2"), 40))
        add("delivery_city", _clip(to.get("city"), 40))
        add("delivery_country", "CA")
        add("delivery_email", _clip(to.get("email"), 100))
        add("delivery_name", to_name)
        add("delivery_phone", _digits_phone(to.get("phone") or self.partner_id.phone))
        add("delivery_postal_code", _postal(to.get("postalCode")))
        add("delivery_province", (to.get("state") or "").upper()[:2])
        add("dimension_unit", "I")
        add("pickup_address_line_1", _clip(frm.get("streetAddress") or self.partner_id.street, 40))
        add("pickup_address_line_2", _clip(frm.get("streetAddress2"), 40))
        add("pickup_city", _clip(frm.get("city") or self.partner_id.city, 40))
        add("pickup_email", _clip(frm.get("email") or self.email, 100))
        add("pickup_name", from_name)
        add("pickup_phone", _digits_phone(frm.get("phone") or self.partner_id.phone))
        add("pickup_postal_code", _postal(frm.get("postalCode") or self.partner_id.zip))
        add("pickup_province", (frm.get("state") or self.partner_id.state_id.code or "ON").upper()[:2])
        add("reported_weight_unit", "L")
        add("service_type", service_type)
        add("shipper_num", self._mh_loomis_shipper())
        add("shipping_date", day.strftime("%Y%m%d"))

        info_str = []
        if attention and attention.lower() != to_name.lower():
            info_str.append(self._mh_loomis_pair("shipment_info_str", "ATTENTION", attention))
        if ref1:
            info_str.append(self._mh_loomis_pair("shipment_info_str", "REFERENCE", _clip(ref1, 40)))
        signature = "NSR" if "NO_SIGNATURE_REQUIRED" in (rate_request.get("serviceOptions") or []) else ""
        info_str.append(self._mh_loomis_pair("shipment_info_str", "SIGNATURE", signature))
        el["shipment_info_str"] = "".join(info_str)
        el["packages"] = self._mh_loomis_packages(rate_request, ref2=ref2)
        return "".join(el[k] for k in sorted(el))

    # ------------------------------------------------------------------
    # rates
    # ------------------------------------------------------------------
    def _mh_loomis_get_rates(self, rate_request):
        """(estimates, messages) for every Loomis service."""
        self.ensure_one()
        key = (self.id, self.sudo().mh_loomis_environment, repr(sorted((rate_request or {}).items(), key=str)))
        now = time.time()
        cached = _LOOMIS_CACHE.get(key)
        if cached and now - cached[0] < _LOOMIS_CACHE_TTL:
            return cached[1]
        shipment = self._mh_loomis_shipment_xml(rate_request, "ALL", self._mh_loomis_ship_date())
        result = self._mh_loomis_call(
            "rating", "getRates",
            "{password}<xsd:shipment>%s</xsd:shipment>{user_id}" % shipment)
        estimates = []
        for res in _iter(result, "getRatesResult"):
            for ship in [n for n in res if _local(n.tag) == "shipment"]:
                code = _text(ship, "service_type")
                nums = _pairs(ship, "shipment_info_num")
                total = _float(nums.get("TOTAL_CHARGE"))
                if not code or not total:
                    continue
                taxes = _float(_text(ship, "tax_charge_1")) + _float(_text(ship, "tax_charge_2"))
                estimates.append({
                    "service_code": code,
                    "service_name": LOOMIS_SERVICES.get(code, code),
                    "amount": round(total - taxes, 2),
                    "total_with_tax": round(total, 2),
                    "transit_days": _text(ship, "transit_time"),
                    "estimated_delivery": _text(ship, "estimated_delivery_date"),
                })
        out = (estimates, [])
        if estimates:
            if len(_LOOMIS_CACHE) > _LOOMIS_CACHE_MAX:
                _LOOMIS_CACHE.clear()
            _LOOMIS_CACHE[key] = (now, out)
        return out

    def _mh_loomis_shiptime_services(self):
        """{service code: (shiptime carrier id, service name)} for Loomis."""
        self.ensure_one()
        found = {}
        services = self.sudo().mh_shipengine_service_ids.filtered(
            lambda s: s.active and (s.carrier_code or "").startswith("loomis"))
        for service in services:
            found.setdefault(service.service_code or "", (
                service.carrier_id.shipengine_carrier_id or "", service.name or ""))
        return found

    def _mh_loomis_direct_quotes(self, rate_request):
        self.ensure_one()
        estimates, messages = self._mh_loomis_get_rates(rate_request)
        services = self._mh_loomis_shiptime_services()
        carrier_ids = [v[0] for v in services.values() if v[0]]
        fallback_carrier = carrier_ids[0] if carrier_ids else "loomis_direct"
        suffix = " (Loomis Test)" if self.sudo().mh_loomis_environment == "test" else ""
        quotes = []
        for est in estimates:
            match = services.get(est["service_code"])
            quotes.append({
                "carrier_id": match[0] if match else fallback_carrier,
                "carrier_code": "loomis_express",
                "carrier_name": "Loomis Express",
                "service_code": est["service_code"],
                "service_name": (match[1] if match else est["service_name"]) + suffix,
                "rate_id": LOOMIS_DIRECT_RATE_PREFIX + est["service_code"],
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
        if not self._mh_loomis_direct_active():
            return super()._mh_shiptime_get_quotes(rate_request)
        origin = ((rate_request.get("from") or {}).get("countryCode") or "").upper()
        destination = ((rate_request.get("to") or {}).get("countryCode") or "").upper()
        if origin != "CA" or destination != "CA":
            return super()._mh_shiptime_get_quotes(rate_request)
        other_error = False
        try:
            quotes, messages = super()._mh_shiptime_get_quotes(rate_request)
        except UserError as exc:
            other_error = exc
            quotes, messages = [], [str(exc)]
        quotes = [q for q in quotes if not (q.get("carrier_code") or "").startswith("loomis")]
        try:
            lo_quotes, lo_messages = self._mh_loomis_direct_quotes(rate_request)
        except UserError as exc:
            lo_quotes, lo_messages = [], [str(exc)]
        except Exception as exc:  # noqa: BLE001 - never lose the other couriers over Loomis
            _logger.exception("Loomis direct rating failed")
            lo_quotes, lo_messages = [], ["Loomis: %s" % exc]
        if other_error and not lo_quotes:
            raise other_error
        return quotes + lo_quotes, list(messages) + list(lo_messages)

    # ------------------------------------------------------------------
    # labels
    # ------------------------------------------------------------------
    def _mh_loomis_is_loomis_label(self, carrier_id, service_id):
        if not self._mh_loomis_direct_active():
            return False
        carrier = str(carrier_id or "")
        ids = {v[0] for v in self._mh_loomis_shiptime_services().values() if v[0]}
        return (carrier in ids or carrier == "loomis_direct") and str(service_id or "") in LOOMIS_SERVICES

    def _mh_loomis_route_create_shipment(self, rate_request, ref1="", ref2=""):
        service = self.env.context.get(LOOMIS_SERVICE_CTX)
        if not service:
            raise UserError(_(
                "Loomis is set to Direct. Create this label from the delivery's "
                "rate shop (Get Rates, then Print Label on a Loomis rate)."))
        return self._mh_loomis_create_shipment(
            rate_request, service, ref1=ref1, ref2=ref2,
            collect=self.env.context.get(LOOMIS_BILL_TO_CTX) or "")

    def _mh_loomis_check_labels_allowed(self):
        """Sandbox labels are free; only Production honours 'Rates only -
        block label purchase'."""
        if self.sudo().mh_loomis_environment == "production":
            self.with_context(**{LOOMIS_SERVICE_CTX: False})._mh_shiptime_check_labels_allowed()

    def _mh_loomis_fetch_label(self, shipment_id):
        for attempt in range(3):
            try:
                result = self._mh_loomis_call(
                    "business", "getLabelsAdvancedV2",
                    "<xsd:format>PNG</xsd:format><xsd:id>%s</xsd:id>{password}{user_id}" % _x(shipment_id))
                images = []
                for label in _iter(result, "label"):
                    if label.text and label.text.strip():
                        images.append(base64.b64decode(label.text.strip()))
                if images:
                    return _png_to_pdf(images)
            except UserError:
                if attempt == 2:
                    raise
            time.sleep(1 + attempt)
        return b""

    def _mh_loomis_void_call(self, shipment_id):
        self._mh_loomis_call("business", "voidShipment", "<xsd:id>%s</xsd:id>{password}{user_id}" % _x(shipment_id))

    def _mh_loomis_create_shipment(self, rate_request, service_code, ref1="", ref2="", collect=""):
        """Buy the Loomis shipment (all boxes in one) and fetch its labels.
        Returns a ShipTime-shaped dict so the delivery stores it like any
        other label."""
        self.ensure_one()
        to = rate_request.get("to") or {}
        if (to.get("countryCode") or "CA").upper() != "CA":
            raise UserError(_("Loomis direct only ships inside Canada."))
        self._mh_loomis_check_labels_allowed()
        day = self._mh_loomis_ship_date()
        shipment = self._mh_loomis_shipment_xml(rate_request, service_code, day, ref1=ref1, ref2=ref2, collect=collect)
        _logger.info("Loomis processShipment %s (%s)", service_code, self.sudo().mh_loomis_environment)
        result = self._mh_loomis_call(
            "business", "processShipment",
            "{password}<xsd:shipment>%s</xsd:shipment>{user_id}" % shipment, timeout=90)
        ships = [n for n in _iter(result, "shipment")]
        ship = ships[0] if ships else None
        shipment_id = _text(ship, "id") if ship is not None else ""
        if not shipment_id or shipment_id == "-1":
            raise UserError(_("Loomis did not return a shipment number:\n%s") % _short(ET.tostring(result, "unicode"), 800))
        pins = []
        for package in [n for n in ship if _local(n.tag) == "packages"]:
            pin = _pairs(package, "package_info_str").get("PIN")
            if pin:
                pins.append(pin)
        if not pins:
            sin = _pairs(ship, "shipment_info_str").get("SIN")
            if sin:
                pins.append(sin)
        nums = _pairs(ship, "shipment_info_num")
        try:
            pdf = self._mh_loomis_fetch_label(shipment_id)
            if not pdf:
                raise UserError(_("Loomis sent no label image."))
        except Exception as exc:
            try:
                self._mh_loomis_void_call(shipment_id)
            except Exception:  # noqa: BLE001
                _logger.exception("Loomis: could not void %s after a failed label", shipment_id)
            raise UserError(_("Loomis created shipment %(id)s but its label could not be fetched, so it was voided.\n%(e)s") % {
                "id": shipment_id, "e": exc})
        if len(_LOOMIS_LABELS) > 50:
            _LOOMIS_LABELS.clear()
        _LOOMIS_LABELS[shipment_id] = pdf
        environment = self.sudo().mh_loomis_environment
        self.env["mh.loomis.shipment"].sudo().create({
            "company_id": self.id,
            "shipment_id": shipment_id,
            "tracking_pins": ", ".join(pins),
            "shipping_date": day,
            "environment": environment,
            "service_code": service_code,
            "collect_account": collect,
            "total_charge": _float(nums.get("TOTAL_CHARGE")),
            "order_ref": ref1,
            "picking_ref": ref2,
            "raw_response": ET.tostring(result, "unicode")[:20000],
        })
        return {
            "shipId": "LOOMIS-%s" % shipment_id,
            "loomisShipment": shipment_id,
            "loomisEnvironment": environment,
            "trackingNumbers": pins or [shipment_id],
            "labelUrl": False,
            "carrierTrackingUrl": "https://www.loomis-express.com/loomship/Track/TrackStatus?wbs=%s" % (pins[0] if pins else ""),
        }

    def _mh_loomis_label_pdf(self, shipment_id):
        self.ensure_one()
        cached = _LOOMIS_LABELS.pop(shipment_id, None)
        return cached or self._mh_loomis_fetch_label(shipment_id)

    def _mh_loomis_void(self, shipment_id):
        self.ensure_one()
        record = self.env["mh.loomis.shipment"].sudo().search([("shipment_id", "=", shipment_id)], limit=1)
        if record and record.state == "closed":
            raise UserError(_(
                "Loomis shipment %s was already closed on an end-of-day manifest, so Loomis "
                "will not void it. Call Loomis customer service to cancel it.") % shipment_id)
        self._mh_loomis_void_call(shipment_id)
        if record:
            record.state = "voided"
        return _("%s voided") % shipment_id

    # ------------------------------------------------------------------
    # end of day
    # ------------------------------------------------------------------
    def _mh_loomis_close(self, until=None, manual=False):
        """endOfDay for every shipping date with open shipments (<= until),
        then getManifest. Returns the last mh.loomis.manifest, or False."""
        self.ensure_one()
        environment = self.sudo().mh_loomis_environment
        Shipment = self.env["mh.loomis.shipment"].sudo()
        domain = [("company_id", "=", self.id), ("state", "=", "created"), ("environment", "=", environment)]
        if until:
            domain.append(("shipping_date", "<=", until))
        pending = Shipment.search(domain)
        if not pending:
            return False
        Manifest = self.env["mh.loomis.manifest"].sudo()
        shipper = self._mh_loomis_shipper()
        last = False
        for day in sorted(set(pending.mapped("shipping_date"))):
            todays = pending.filtered(lambda s: s.shipping_date == day)
            try:
                result = self._mh_loomis_call(
                    "business", "endOfDay",
                    "<xsd:date>%s</xsd:date>{password}<xsd:shipper_num>%s</xsd:shipper_num>{user_id}"
                    % (day.strftime("%Y%m%d"), _x(shipper)), timeout=120)
            except UserError as exc:
                Manifest.create({
                    "company_id": self.id, "environment": environment, "state": "failed",
                    "shipping_date": day, "shipment_count": len(todays), "manual": manual,
                    "message": str(exc),
                })
                if manual:
                    raise
                _logger.warning("Loomis end of day failed: %s", exc)
                continue
            number = _text(result, "manifest_num")
            manifest = Manifest.create({
                "company_id": self.id, "environment": environment, "state": "done",
                "shipping_date": day, "manifest_num": number, "shipment_count": len(todays),
                "manual": manual, "raw_response": ET.tostring(result, "unicode")[:20000],
                "message": _("%s shipment(s) closed.") % len(todays),
            })
            todays.write({"state": "closed", "manifest_id": manifest.id})
            if number:
                manifest._mh_fetch_pdf()
            last = manifest
        return last

    @api.model
    def _cron_mh_loomis_close(self):
        for company in self.sudo().search([("mh_loomis_connect_via", "=", "direct"), ("mh_loomis_auto_close", "=", True)]):
            if not company._mh_loomis_direct_active():
                continue
            now = company._mh_loomis_local_now()
            if now.weekday() >= 5 or now.hour + now.minute / 60.0 < (company.mh_loomis_close_time or 16.75):
                continue
            try:
                company._mh_loomis_close(until=now.date())
            except Exception:  # noqa: BLE001 - one company must not stop the others
                _logger.exception("Loomis end of day failed for %s", company.name)

    # ------------------------------------------------------------------
    # buttons
    # ------------------------------------------------------------------
    def action_mh_loomis_test_connection(self):
        """Reach Loomis (getVersion, no login), then price a box."""
        self.ensure_one()
        result = self._mh_loomis_call("rating", "getVersion", "", with_auth=False)
        version = _text(result, "version")
        if not self._mh_loomis_direct_active() and not (self.sudo().mh_loomis_user and self.sudo().mh_loomis_account):
            return _notify(_("Loomis Reached"), _("LShip version %s answers. Enter the User ID, Password and Shipper # to test rates.") % version)
        return self.action_mh_loomis_test_rate()

    def action_mh_loomis_test_rate(self):
        """Rate a 5 lb box from the company to Montreal QC and list the services."""
        self.ensure_one()
        rate_request = {
            "from": self._mh_shiptime_address(self.partner_id),
            "to": {"companyName": "Rate Test", "attention": "Rate Test",
                   "streetAddress": "275 Notre-Dame St E", "city": "Montreal",
                   "state": "QC", "countryCode": "CA", "postalCode": "H2Y 1C6", "phone": "5145550100"},
            "lineItems": [{"weight": 5.0, "length": 12, "width": 10, "height": 6}],
        }
        _LOOMIS_CACHE.clear()
        estimates, _messages = self._mh_loomis_get_rates(rate_request)
        if not estimates:
            raise UserError(_("Loomis returned no rates for a 5 lb box to Montreal QC."))
        return _notify(
            _("Loomis Connected (%s) - 5 lb to Montreal QC") % dict(self._fields["mh_loomis_environment"].selection).get(
                self.sudo().mh_loomis_environment),
            ", ".join("%s %.2f" % (LOOMIS_SERVICES.get(e["service_code"], e["service_code"]), e["amount"]) for e in estimates),
            sticky=True,
        )

    def action_mh_loomis_close_now(self):
        self.ensure_one()
        manifest = self._mh_loomis_close(manual=True)
        if not manifest:
            raise UserError(_("No direct Loomis shipments are waiting for end of day."))
        return {
            "type": "ir.actions.act_window",
            "res_model": "mh.loomis.manifest",
            "res_id": manifest.id,
            "view_mode": "form",
            "target": "current",
        }


class MhLoomisShipment(models.Model):
    _name = "mh.loomis.shipment"
    _description = "Loomis Direct Shipment"
    _order = "id desc"
    _rec_name = "shipment_id"

    company_id = fields.Many2one("res.company", required=True, index=True)
    shipment_id = fields.Char(required=True, index=True, string="Loomis Shipment #")
    tracking_pins = fields.Char(string="Tracking PIN(s)")
    shipping_date = fields.Date(index=True)
    environment = fields.Selection([("test", "Sandbox"), ("production", "Production")])
    service_code = fields.Char(string="Service")
    collect_account = fields.Char(string="Collect Account")
    total_charge = fields.Float(string="Total (incl. tax)")
    order_ref = fields.Char(string="Order")
    picking_ref = fields.Char(string="Delivery")
    state = fields.Selection([
        ("created", "Awaiting End of Day"),
        ("closed", "Closed"),
        ("voided", "Voided"),
    ], default="created", required=True, index=True)
    manifest_id = fields.Many2one("mh.loomis.manifest", ondelete="set null")
    raw_response = fields.Text(string="Loomis Response")


class MhLoomisManifest(models.Model):
    _name = "mh.loomis.manifest"
    _description = "Loomis End of Day Manifest"
    _order = "id desc"

    name = fields.Char(compute="_compute_name", store=True)
    company_id = fields.Many2one("res.company", required=True)
    environment = fields.Selection([("test", "Sandbox"), ("production", "Production")])
    state = fields.Selection([("done", "Closed"), ("failed", "Failed")], required=True)
    manual = fields.Boolean(string="Sent by Hand")
    shipping_date = fields.Date()
    manifest_num = fields.Char(string="Manifest #")
    shipment_count = fields.Integer(string="Shipments")
    message = fields.Text()
    raw_response = fields.Text(string="Loomis Response")
    attachment_id = fields.Many2one("ir.attachment", string="Manifest PDF")
    shipment_ids = fields.One2many("mh.loomis.shipment", "manifest_id")

    @api.depends("shipping_date", "manifest_num")
    def _compute_name(self):
        for manifest in self:
            manifest.name = "%s %s" % (manifest.shipping_date or "", manifest.manifest_num or "")

    def _mh_fetch_pdf(self):
        self.ensure_one()
        company = self.company_id
        try:
            result = company._mh_loomis_call(
                "business", "getManifest",
                "<xsd:manifest_num>%s</xsd:manifest_num>{password}<xsd:shipper_num>%s</xsd:shipper_num>"
                "<xsd:type>S</xsd:type>{user_id}" % (_x(self.manifest_num), _x(company._mh_loomis_shipper())),
                timeout=90)
            blob = _text(result, "manifest")
            content = base64.b64decode(blob) if blob else b""
        except Exception as exc:  # noqa: BLE001 - the day is closed either way
            self.message = (self.message or "") + "\n" + _("Manifest PDF could not be fetched: %s") % exc
            return False
        if not content:
            return False
        self.attachment_id = self.env["ir.attachment"].sudo().create({
            "name": "Loomis Manifest %s.pdf" % (self.manifest_num or self.shipping_date),
            "type": "binary",
            "datas": base64.b64encode(content),
            "res_model": "mh.loomis.manifest",
            "res_id": self.id,
            "mimetype": "application/pdf",
        })
        return True

    def action_fetch_pdf(self):
        self.ensure_one()
        if not self.manifest_num:
            raise UserError(_("This end of day has no Loomis manifest number."))
        if not self._mh_fetch_pdf():
            raise UserError(self.message or _("Loomis sent no manifest PDF."))
        return self.action_open_pdf()

    def action_open_pdf(self):
        self.ensure_one()
        if not self.attachment_id:
            raise UserError(_("No manifest PDF yet - use Fetch Manifest PDF."))
        return {"type": "ir.actions.act_url", "url": "/web/content/%s?download=false" % self.attachment_id.id, "target": "new"}
