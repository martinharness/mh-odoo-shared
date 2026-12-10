"""Purolator rates straight from Purolator (E-Ship Web Services, SOAP v2).

When Purolator's "Connect via" is Direct, every rate lookup the module makes
(rate shop and website checkout both go through _mh_shiptime_get_quotes) keeps
ShipTime's quotes for the other couriers, drops ShipTime's Purolator quotes
and adds Purolator's own GetFullEstimate prices for the same shipment.

Scope of this step: Canadian domestic rates only. A shipment to the US or
overseas keeps ShipTime's Purolator quotes. Labels: a Purolator rate printed from the
rate shop is bought from Purolator (CreateShipment), its thermal 4x6 label is
fetched with GetDocuments and stored on the delivery like a ShipTime label,
and Void calls Purolator's VoidShipment. The delivery keeps the shipment as
'PURO-<PIN>' in the ShipTime shipment field.

Each direct quote is matched to the ShipTime Purolator service of the same
name (ServiceID "PurolatorExpress9AM" <-> "Purolator Express 9AM"), so the
existing Allowed Rate Shop / Website ticks and handling charges keep working.
"""

import base64
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

from .direct_couriers import _short

_logger = logging.getLogger(__name__)

PURO_ESTIMATING_VERSION = "2.1"
PURO_SHIPPING_VERSION = "2.1"
PURO_DOCUMENTS_VERSION = "1.3"
DIRECT_RATE_PREFIX = "puro-direct:"
PURO_SERVICE_CTX = "mh_puro_service_id"
PURO_BILL_TO_CTX = "mh_puro_bill_to"
_PURO_CACHE = {}
_PURO_CACHE_TTL = 300  # seconds
_PURO_CACHE_MAX = 200
_PURO_LABELS = {}  # PIN -> label PDF, between buying and storing it


def _x(value):
    return escape(str(value if value is not None else ""))


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _children(node, name):
    return [child for child in node.iter() if _local(child.tag) == name]


def _text(node, name, default=""):
    for child in node:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return default


def _service_key(name):
    value = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return value.replace("purolator", "")


def _split_street(street):
    """'123 Main Street' -> ('123', 'Main Street'). Purolator wants the civic
    number and the street name in separate fields."""
    street = (street or "").strip()
    match = re.match(r"^\s*(\d+[A-Za-z]?)[\s,-]+(.+)$", street)
    if match:
        return match.group(1), match.group(2).strip()
    return "", street


def _phone_parts(raw):
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) >= 10:
        return "1", digits[:3], digits[3:10]
    return "1", "519", "6982754"


class ResCompanyPurolatorDirect(models.Model):
    _inherit = "res.company"

    # ------------------------------------------------------------------
    # request building
    # ------------------------------------------------------------------
    def _mh_puro_direct_active(self):
        self.ensure_one()
        company = self.sudo()
        return bool(
            company.mh_puro_connect_via == "direct"
            and company.mh_puro_key
            and company.mh_puro_password
            and company.mh_puro_account
        )

    def _mh_puro_address_xml(self, address):
        """A ShipTime address dict (the shape the rate request already holds)
        as a Purolator v2 Address."""
        number, name = _split_street(address.get("streetAddress"))
        name_line = (address.get("attention") or address.get("companyName") or "Receiving")[:30]
        company_line = (address.get("companyName") or "")[:30]
        # A person with no company gets their name as companyName too; printing
        # it twice on the label helps nobody.
        if company_line.strip().lower() == name_line.strip().lower():
            company_line = ""
        country, area, phone = _phone_parts(address.get("phone") or self.partner_id.phone)
        return (
            "<v2:Address>"
            "<v2:Name>%(name)s</v2:Name>"
            "%(company)s"
            "<v2:StreetNumber>%(number)s</v2:StreetNumber>"
            "<v2:StreetName>%(street)s</v2:StreetName>"
            "%(street2)s"
            "<v2:City>%(city)s</v2:City>"
            "<v2:Province>%(province)s</v2:Province>"
            "<v2:Country>%(country)s</v2:Country>"
            "<v2:PostalCode>%(postal)s</v2:PostalCode>"
            "<v2:PhoneNumber><v2:CountryCode>%(pc)s</v2:CountryCode>"
            "<v2:AreaCode>%(pa)s</v2:AreaCode><v2:Phone>%(pp)s</v2:Phone></v2:PhoneNumber>"
            "</v2:Address>"
        ) % {
            "name": _x(name_line),
            "company": "<v2:Company>%s</v2:Company>" % _x(company_line) if company_line else "",
            "number": _x(number or "0"),
            "street": _x((name or "-")[:35]),
            "street2": "<v2:StreetAddress2>%s</v2:StreetAddress2>" % _x(address["streetAddress2"][:25])
            if address.get("streetAddress2") else "",
            "city": _x(address.get("city") or ""),
            "province": _x(address.get("state") or ""),
            "country": _x(address.get("countryCode") or "CA"),
            "postal": _x((address.get("postalCode") or "").replace(" ", "")),
            "pc": country,
            "pa": area,
            "pp": phone,
        }

    def _mh_puro_estimate_body(self, rate_request):
        items = rate_request.get("lineItems") or [{"weight": 1.0}]
        total_weight = max(round(sum(float(i.get("weight") or 0.0) for i in items), 1), 1.0)
        pieces = "".join(
            "<v2:Piece>"
            "<v2:Weight><v2:Value>%(w)s</v2:Value><v2:WeightUnit>lb</v2:WeightUnit></v2:Weight>"
            "<v2:Length><v2:Value>%(l)s</v2:Value><v2:DimensionUnit>in</v2:DimensionUnit></v2:Length>"
            "<v2:Width><v2:Value>%(wd)s</v2:Value><v2:DimensionUnit>in</v2:DimensionUnit></v2:Width>"
            "<v2:Height><v2:Value>%(h)s</v2:Value><v2:DimensionUnit>in</v2:DimensionUnit></v2:Height>"
            "</v2:Piece>" % {
                "w": max(round(float(i.get("weight") or 1.0), 1), 1.0),
                "l": max(int(round(float(i.get("length") or 1.0))), 1),
                "wd": max(int(round(float(i.get("width") or 1.0))), 1),
                "h": max(int(round(float(i.get("height") or 1.0))), 1),
            }
            for i in items
        )
        account = _x(self.sudo().mh_puro_account)
        ship_date = (rate_request.get("shipDate") or fields.Date.to_string(fields.Date.context_today(self)))[:10]
        return (
            "<v2:GetFullEstimateRequest><v2:Shipment>"
            "<v2:SenderInformation>%(sender)s</v2:SenderInformation>"
            "<v2:ReceiverInformation>%(receiver)s</v2:ReceiverInformation>"
            "<v2:ShipmentDate>%(date)s</v2:ShipmentDate>"
            "<v2:PackageInformation>"
            "<v2:ServiceID>PurolatorGround</v2:ServiceID>"
            "<v2:TotalWeight><v2:Value>%(tw)s</v2:Value><v2:WeightUnit>lb</v2:WeightUnit></v2:TotalWeight>"
            "<v2:TotalPieces>%(n)s</v2:TotalPieces>"
            "<v2:PiecesInformation>%(pieces)s</v2:PiecesInformation>"
            "</v2:PackageInformation>"
            "<v2:PaymentInformation><v2:PaymentType>Sender</v2:PaymentType>"
            "<v2:RegisteredAccountNumber>%(acct)s</v2:RegisteredAccountNumber>"
            "<v2:BillingAccountNumber>%(acct)s</v2:BillingAccountNumber></v2:PaymentInformation>"
            "<v2:PickupInformation><v2:PickupType>DropOff</v2:PickupType></v2:PickupInformation>"
            "</v2:Shipment>"
            "<v2:ShowAlternativeServicesIndicator>true</v2:ShowAlternativeServicesIndicator>"
            "</v2:GetFullEstimateRequest>"
        ) % {
            "sender": self._mh_puro_address_xml(rate_request.get("from") or {}),
            "receiver": self._mh_puro_address_xml(rate_request.get("to") or {}),
            "date": ship_date,
            "tw": total_weight,
            "n": len(items),
            "pieces": pieces,
            "acct": account,
        }

    # ------------------------------------------------------------------
    # response parsing
    # ------------------------------------------------------------------
    @staticmethod
    def _mh_puro_errors(root):
        messages = []
        for error in _children(root, "Error"):
            code = _text(error, "Code")
            description = _text(error, "Description")
            messages.append("Purolator %s: %s" % (code, description) if code else "Purolator: %s" % description)
        for fault in _children(root, "faultstring"):
            messages.append("Purolator: %s" % (fault.text or "").strip())
        return messages

    def _mh_puro_parse_estimates(self, root):
        estimates = []
        for est in _children(root, "ShipmentEstimate"):
            service_id = _text(est, "ServiceID")
            if not service_id:
                continue
            total = float(_text(est, "TotalPrice", "0") or 0.0)
            taxes = 0.0
            for tax in _children(est, "Tax"):
                taxes += float(_text(tax, "Amount", "0") or 0.0)
            estimates.append({
                "service_id": service_id,
                "amount": round(total - taxes, 2),
                "total_with_tax": round(total, 2),
                "transit_days": _text(est, "EstimatedTransitDays"),
                "delivery_date": _text(est, "ExpectedDeliveryDate"),
            })
        return estimates

    def _mh_puro_get_estimates(self, rate_request):
        """(estimates, messages) for one rate request, cached for 5 minutes so
        the parallel checkout calls for one cart ask Purolator once."""
        self.ensure_one()
        key = (self.id, self.sudo().mh_puro_environment, json.dumps(rate_request, sort_keys=True))
        now = time.time()
        cached = _PURO_CACHE.get(key)
        if cached and now - cached[0] < _PURO_CACHE_TTL:
            return cached[1]
        status, text = self._mh_puro_soap(
            "Estimating/EstimatingService.asmx",
            "GetFullEstimate",
            self._mh_puro_estimate_body(rate_request),
            version=PURO_ESTIMATING_VERSION,
        )
        try:
            root = ET.fromstring(text.encode("utf-8"))
        except ET.ParseError:
            return [], ["Purolator answered HTTP %s with something that is not XML." % status]
        messages = self._mh_puro_errors(root)
        estimates = self._mh_puro_parse_estimates(root) if status == 200 else []
        if status != 200 and not messages:
            messages = ["Purolator answered HTTP %s." % status]
        result = (estimates, messages)
        if estimates:
            if len(_PURO_CACHE) > _PURO_CACHE_MAX:
                _PURO_CACHE.clear()
            _PURO_CACHE[key] = (now, result)
        return result

    # ------------------------------------------------------------------
    # quotes in the module's own shape
    # ------------------------------------------------------------------
    def _mh_puro_shiptime_services(self):
        """{service key: (shiptime carrier id, shiptime service code, name)}"""
        self.ensure_one()
        found = {}
        services = self.sudo().mh_shipengine_service_ids.filtered(
            lambda s: s.active and (s.carrier_code or "").startswith("purolator")
        )
        for service in services:
            found.setdefault(_service_key(service.name), (
                service.carrier_id.shipengine_carrier_id or "",
                service.service_code or "",
                service.name or "",
            ))
        return found

    def _mh_puro_direct_quotes(self, rate_request):
        self.ensure_one()
        estimates, messages = self._mh_puro_get_estimates(rate_request)
        services = self._mh_puro_shiptime_services()
        carrier_ids = [v[0] for v in services.values() if v[0]]
        fallback_carrier = carrier_ids[0] if carrier_ids else "purolator_direct"
        test_suffix = " (Purolator Test)" if self.sudo().mh_puro_environment == "test" else ""
        quotes = []
        for est in estimates:
            match = services.get(_service_key(est["service_id"]))
            pretty = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", est["service_id"])
            quotes.append({
                "carrier_id": match[0] if match else fallback_carrier,
                "carrier_code": "purolator_ca",
                "carrier_name": "Purolator",
                "service_code": match[1] if match else "PURO:%s" % est["service_id"],
                "service_name": (match[2] if match else pretty) + test_suffix,
                "rate_id": DIRECT_RATE_PREFIX + est["service_id"],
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
        if not self._mh_puro_direct_active():
            return super()._mh_shiptime_get_quotes(rate_request)
        origin = ((rate_request.get("from") or {}).get("countryCode") or "").upper()
        destination = ((rate_request.get("to") or {}).get("countryCode") or "").upper()
        if origin != "CA" or destination != "CA":
            return super()._mh_shiptime_get_quotes(rate_request)

        shiptime_error = False
        try:
            quotes, messages = super()._mh_shiptime_get_quotes(rate_request)
        except UserError as exc:
            shiptime_error = exc
            quotes, messages = [], [str(exc)]
        quotes = [q for q in quotes if not (q.get("carrier_code") or "").startswith("purolator")]

        try:
            puro_quotes, puro_messages = self._mh_puro_direct_quotes(rate_request)
        except UserError as exc:
            puro_quotes, puro_messages = [], [str(exc)]
        except Exception as exc:  # noqa: BLE001 - never lose the other couriers over Purolator
            _logger.exception("Purolator direct rating failed")
            puro_quotes, puro_messages = [], ["Purolator: %s" % exc]

        if shiptime_error and not puro_quotes:
            raise shiptime_error
        return quotes + puro_quotes, list(messages) + list(puro_messages)

    def _mh_puro_is_purolator_label(self, carrier_id, service_id):
        """True when a label request is for Purolator while Purolator is on Direct."""
        if not self._mh_puro_direct_active():
            return False
        carrier = str(carrier_id or "")
        purolator_ids = {v[0] for v in self._mh_puro_shiptime_services().values() if v[0]}
        return carrier in purolator_ids or carrier == "purolator_direct" or str(service_id or "").startswith("PURO:")

    def _mh_puro_route_create_shipment(self, rate_request, ref1="", ref2=""):
        """Buy a Purolator label from Purolator itself. The rate shop passes the
        Purolator ServiceID it quoted in the context; any other label path has
        no direct ServiceID and is refused rather than bought through ShipTime
        at a price that came from Purolator. (Hooked in from
        wizards/purolator_direct_wizard.py, which loads after
        shiptime_quote_ship.py - that file replaces the label purchase
        without calling super.)"""
        puro_service = self.env.context.get(PURO_SERVICE_CTX)
        if not puro_service:
            raise UserError(_(
                "Purolator is set to Direct. Create this label from the delivery's "
                "rate shop (Get Rates, then Print Label on a Purolator rate)."
            ))
        return self._mh_puro_create_shipment(
            rate_request, puro_service, ref1=ref1, ref2=ref2,
            bill_to=self.env.context.get(PURO_BILL_TO_CTX),
        )

    # ------------------------------------------------------------------
    # labels: CreateShipment, GetDocuments, VoidShipment
    # ------------------------------------------------------------------
    def _mh_puro_check_labels_allowed(self):
        """Test labels are free - only real (Production) labels honour the
        company's 'Rates only - block label purchase' switch."""
        if self.sudo().mh_puro_environment == "production":
            self.with_context(**{PURO_SERVICE_CTX: False})._mh_shiptime_check_labels_allowed()

    def _mh_puro_create_shipment_body(self, rate_request, service_id, ref1="", ref2="", bill_to=False):
        items = rate_request.get("lineItems") or [{"weight": 1.0}]
        estimate = self._mh_puro_estimate_body(rate_request)
        start = estimate.index("<v2:SenderInformation>")
        end = estimate.index("<v2:PackageInformation>")
        parties_and_date = estimate[start:end]
        pieces = estimate[estimate.index("<v2:PiecesInformation>"):estimate.index("</v2:PackageInformation>")]
        total_weight = max(round(sum(float(i.get("weight") or 0.0) for i in items), 1), 1.0)
        account = _x(self.sudo().mh_puro_account)
        if bill_to:
            payment = (
                "<v2:PaymentInformation><v2:PaymentType>%s</v2:PaymentType>"
                "<v2:RegisteredAccountNumber>%s</v2:RegisteredAccountNumber>"
                "<v2:BillingAccountNumber>%s</v2:BillingAccountNumber></v2:PaymentInformation>"
            ) % (_x(bill_to.get("type") or "Receiver"), account, _x(bill_to["account"]))
        else:
            payment = (
                "<v2:PaymentInformation><v2:PaymentType>Sender</v2:PaymentType>"
                "<v2:RegisteredAccountNumber>%(a)s</v2:RegisteredAccountNumber>"
                "<v2:BillingAccountNumber>%(a)s</v2:BillingAccountNumber></v2:PaymentInformation>"
            ) % {"a": account}
        refs = "".join(
            "<v2:%s>%s</v2:%s>" % (tag, _x(value[:30]), tag)
            for tag, value in (("Reference1", ref1), ("Reference2", ref2)) if value
        )
        return (
            "<v2:CreateShipmentRequest><v2:Shipment>"
            "%(parties)s"
            "<v2:PackageInformation>"
            "<v2:ServiceID>%(service)s</v2:ServiceID>"
            "<v2:TotalWeight><v2:Value>%(tw)s</v2:Value><v2:WeightUnit>lb</v2:WeightUnit></v2:TotalWeight>"
            "<v2:TotalPieces>%(n)s</v2:TotalPieces>"
            "%(pieces)s"
            "%(options)s"
            "</v2:PackageInformation>"
            "%(payment)s"
            "<v2:PickupInformation><v2:PickupType>DropOff</v2:PickupType></v2:PickupInformation>"
            "%(refs)s"
            "</v2:Shipment>"
            "<v2:PrinterType>Thermal</v2:PrinterType>"
            "</v2:CreateShipmentRequest>"
        ) % {
            "parties": parties_and_date,
            "service": _x(service_id),
            "tw": total_weight,
            "n": len(items),
            "pieces": pieces,
            "options": (
                "<v2:OptionsInformation><v2:Options><v2:OptionIDValuePair>"
                "<v2:ID>OriginSignatureNotRequired</v2:ID><v2:Value>true</v2:Value>"
                "</v2:OptionIDValuePair></v2:Options></v2:OptionsInformation>"
            ) if "NO_SIGNATURE_REQUIRED" in (rate_request.get("serviceOptions") or []) else "",
            "payment": payment,
            "refs": "<v2:TrackingReferenceInformation>%s</v2:TrackingReferenceInformation>" % refs if refs else "",
        }

    def _mh_puro_create_shipment(self, rate_request, service_id, ref1="", ref2="", bill_to=False):
        """Buy the label from Purolator; returns a dict in ShipTime's
        ShipResponse shape (shipId, trackingNumbers, labelUrl,
        carrierTrackingUrl) so the delivery stores it like any other label."""
        self.ensure_one()
        self._mh_puro_check_labels_allowed()
        body = self._mh_puro_create_shipment_body(rate_request, service_id, ref1=ref1, ref2=ref2, bill_to=bill_to)
        _logger.info("Purolator CreateShipment %s (%s)", service_id, self.sudo().mh_puro_environment)
        status, text = self._mh_puro_soap(
            "Shipping/ShippingService.asmx", "CreateShipment", body, version=PURO_SHIPPING_VERSION)
        try:
            root = ET.fromstring(text.encode("utf-8"))
        except ET.ParseError:
            raise UserError(_("Purolator answered HTTP %s with something that is not XML.") % status)
        errors = self._mh_puro_errors(root)
        shipment_pin = ""
        for node in _children(root, "ShipmentPIN"):
            shipment_pin = _text(node, "Value")
            if shipment_pin:
                break
        if errors or not shipment_pin:
            raise UserError(_("Purolator did not create the shipment:\n%s") % (
                "\n".join(errors) or _short(text)))
        # Fetch the label now: a shipment whose label cannot be printed is
        # voided straight away rather than left open (and billed) at Purolator.
        content, detail = b"", ""
        for attempt in range(3):
            content, detail = self._mh_puro_fetch_documents(shipment_pin)
            if content:
                break
            time.sleep(2 + attempt * 2)
        if not content:
            try:
                self._mh_puro_void_shipment(shipment_pin)
                voided = _("It has been voided.")
            except UserError as exc:
                voided = _("Voiding it failed too - void PIN %(pin)s in Purolator E-Ship: %(err)s") % {
                    "pin": shipment_pin, "err": exc}
            raise UserError(_(
                "Purolator created shipment %(pin)s but its label could not be fetched. %(voided)s\n"
                "Purolator said: %(detail)s") % {"pin": shipment_pin, "voided": voided, "detail": detail})
        if len(_PURO_LABELS) > 50:
            _PURO_LABELS.clear()
        _PURO_LABELS[shipment_pin] = content
        piece_pins = []
        for node in _children(root, "PiecePIN"):
            value = _text(node, "Value")
            if value and value not in piece_pins:
                piece_pins.append(value)
        return {
            "shipId": "PURO-%s" % shipment_pin,
            "purolatorPin": shipment_pin,
            "purolatorEnvironment": self.sudo().mh_puro_environment,
            "purolatorService": service_id,
            "purolatorBillTo": bill_to or False,
            "trackingNumbers": piece_pins or [shipment_pin],
            "labelUrl": False,
            "carrierTrackingUrl": "https://www.purolator.com/en/shipping/tracker?pins=%s" % shipment_pin,
        }

    def _mh_puro_fetch_documents(self, pin):
        """(pdf bytes or b'', Purolator's answer shortened) for a shipment PIN."""
        self.ensure_one()
        body = (
            "<v1:GetDocumentsRequest>"
            "<v1:OutputType>PDF</v1:OutputType><v1:Synchronous>true</v1:Synchronous>"
            "<v1:DocumentCriterium><v1:DocumentCriteria>"
            "<v1:PIN><v1:Value>%s</v1:Value></v1:PIN>"
            "<v1:DocumentTypes><v1:DocumentType>DomesticBillOfLadingThermal</v1:DocumentType></v1:DocumentTypes>"
            "</v1:DocumentCriteria></v1:DocumentCriterium>"
            "</v1:GetDocumentsRequest>"
        ) % _x(pin)
        status, text = self._mh_puro_soap(
            "ShippingDocuments/ShippingDocumentsService.asmx", "GetDocuments", body,
            version=PURO_DOCUMENTS_VERSION, api="V1", ns="v1")
        try:
            root = ET.fromstring(text.encode("utf-8"))
        except ET.ParseError:
            return b"", "HTTP %s: %s" % (status, _short(text, 400))
        errors = self._mh_puro_errors(root)
        for node in _children(root, "Data"):
            if node.text and node.text.strip():
                try:
                    content = base64.b64decode(node.text.strip())
                    if content[:4] == b"%PDF":
                        return content, ""
                except Exception:  # noqa: BLE001
                    pass
        urls = [(n.text or "").strip() for n in _children(root, "URL") if (n.text or "").strip()]
        for url in urls:
            try:
                response = requests.get(url, timeout=60)
                if response.status_code == 200 and response.content[:4] == b"%PDF":
                    return response.content, ""
            except requests.RequestException:
                pass
        detail = "; ".join(errors) or ("document URL did not return a PDF" if urls else _short(text, 400))
        return b"", "HTTP %s: %s" % (status, detail)

    def _mh_puro_label_pdf(self, pin):
        """The thermal 4x6 label PDF for a shipment PIN, or b''. A label just
        bought is served from memory (fetched in _mh_puro_create_shipment)."""
        self.ensure_one()
        cached = _PURO_LABELS.pop(str(pin), None)
        if cached:
            return cached
        content, detail = self._mh_puro_fetch_documents(pin)
        if not content:
            _logger.warning("Purolator GetDocuments %s: %s", pin, detail)
        return content

    def _mh_puro_void_shipment(self, pin):
        self.ensure_one()
        body = "<v2:VoidShipmentRequest><v2:PIN><v2:Value>%s</v2:Value></v2:PIN></v2:VoidShipmentRequest>" % _x(pin)
        status, text = self._mh_puro_soap(
            "Shipping/ShippingService.asmx", "VoidShipment", body, version=PURO_SHIPPING_VERSION)
        try:
            root = ET.fromstring(text.encode("utf-8"))
        except ET.ParseError:
            raise UserError(_("Purolator answered HTTP %s with something that is not XML.") % status)
        errors = self._mh_puro_errors(root)
        voided = any((n.text or "").strip().lower() == "true" for n in _children(root, "ShipmentVoided"))
        if errors or not voided:
            raise UserError(_("Purolator did not void shipment %(pin)s:\n%(err)s") % {
                "pin": pin, "err": "\n".join(errors) or _short(text)})
        return {"purolator_voided": pin}

    # ------------------------------------------------------------------
    # button: prove rating works without opening an order
    # ------------------------------------------------------------------
    def action_mh_puro_test_rate(self):
        """Rate a 5 lb box from the company to Montreal QC and list the services."""
        self.ensure_one()
        company_partner = self.partner_id
        rate_request = {
            "from": self._mh_shiptime_address(company_partner),
            "to": {
                "companyName": "Rate Test", "attention": "Rate Test",
                "streetAddress": "275 Notre-Dame St E", "city": "Montreal",
                "state": "QC", "countryCode": "CA", "postalCode": "H2Y 1C6",
                "phone": "5145550100",
            },
            "lineItems": [{"weight": 5.0, "length": 12, "width": 10, "height": 6}],
            "shipDate": fields.Date.to_string(fields.Date.context_today(self)),
        }
        estimates, messages = self._mh_puro_get_estimates(rate_request)
        if not estimates:
            raise UserError(_("Purolator returned no rates.\n%s") % "\n".join(messages or ["-"]))
        lines = ", ".join("%s %.2f" % (e["service_id"], e["amount"]) for e in estimates)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Purolator Rates (5 lb to Montreal QC)"),
                "message": lines,
                "type": "success",
                "sticky": True,
            },
        }
