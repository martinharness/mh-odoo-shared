"""Purolator and UPS pickups (Schedule Pickup on the MH Shipping screen).

Loomis pickups live in models/loomis_pickup.py and are kept on the Loomis
Shipments record. Purolator and UPS pickups are kept here, one
mh.courier.pickup per booking, linked to the delivery and its label.

* Purolator: E-Ship PickUp service v1 (EWS/V1/PickUp/PickUpService.asmx,
  RequestContext 1.2): SchedulePickUp -> PickUpConfirmationNumber,
  VoidPickUp. Same key / password / account as the labels. Purolator needs
  a PickUpLocation code and a ShipmentSummary (without it, it answers
  "Please call 1-888-SHIP-123").
* UPS: Pickup API v2409: POST /api/pickupcreation/v2409/pickup -> PRN,
  DELETE /api/shipments/v2409/pickup/02 (header Prn) to cancel. Paid by the
  shipper account; UPS charges an on-call pickup fee, which UPS returns with
  the booking and is noted on the delivery. The UPS app on developer.ups.com
  needs the Pickup API product.

The pickup address is the label's ship-from: the customer's address on an
inbound (swapped) label, otherwise ours.
"""

import logging
import re
import uuid
import xml.etree.ElementTree as ET

import requests

from odoo import _, fields, models
from odoo.exceptions import UserError

from .direct_couriers import _short
from .purolator_direct import _children, _phone_parts, _split_street, _x
from .ups_direct import UPS_API_VERSION

_logger = logging.getLogger(__name__)

PURO_PICKUP_VERSION = "1.2"
PURO_PICKUP_PATH = "PickUp/PickUpService.asmx"
# Purolator's PickUpLocation codes (mandatory; it lists them in its error).
PURO_LOCATIONS = [
    ("FrontDoor", "Front Door"), ("FrontPorch", "Front Porch"), ("SideDoor", "Side Door"),
    ("BackDoor", "Back Door"), ("BetweenDoors", "Between Doors"), ("OutsideDoor", "Outside Door"),
    ("Garage", "Garage"), ("Mailbox", "Mailbox"), ("Reception", "Reception"), ("FrontDesk", "Front Desk"),
    ("Office", "Office"), ("Shipping", "Shipping"), ("Receiving", "Receiving"), ("LoadingDock", "Loading Dock"),
    ("Warehouse", "Warehouse"), ("MailRoom", "Mail Room"), ("Lobby", "Lobby"), ("Basement", "Basement"),
]


def _hhmm(value):
    """8.5 -> '0830'."""
    value = max(0.0, min(float(value or 0.0), 23.99))
    hours = int(value)
    minutes = int(round((value - hours) * 60))
    if minutes == 60:
        hours, minutes = hours + 1, 0
    return "%02d%02d" % (hours, minutes)


class ResCompanyCourierPickup(models.Model):
    _inherit = "res.company"

    # ------------------------------------------------------------------
    # Purolator
    # ------------------------------------------------------------------
    def _mh_puro_pickup_body(self, tag, values):
        number, street = _split_street(values.get("street"))
        country, area, phone = _phone_parts(values.get("phone") or self.partner_id.phone)
        name = (values.get("attention") or values.get("name") or "Shipping")[:30]
        company = (values.get("name") or "")[:30]
        weight = "%.1f" % min(max(float(values.get("weight") or 1.0), 1.0), 9999.0)
        instructions = " - ".join(p for p in (values.get("location"), values.get("comments")) if p)
        location = values.get("puro_location") or "FrontDoor"
        if location not in dict(PURO_LOCATIONS):
            location = "FrontDoor"
        return (
            "<v1:%(tag)s>"
            "<v1:BillingAccountNumber>%(account)s</v1:BillingAccountNumber>"
            "<v1:PickupInstruction>"
            "<v1:Date>%(date)s</v1:Date>"
            "<v1:AnyTimeAfter>%(ready)s</v1:AnyTimeAfter>"
            "<v1:UntilTime>%(until)s</v1:UntilTime>"
            "<v1:TotalWeight><v1:Value>%(weight)s</v1:Value><v1:WeightUnit>lb</v1:WeightUnit></v1:TotalWeight>"
            "<v1:TotalPieces>%(pieces)s</v1:TotalPieces>"
            "<v1:BoxesIndicator>Boxes</v1:BoxesIndicator>"
            "<v1:PickUpLocation>%(location)s</v1:PickUpLocation>"
            "%(instructions)s"
            "</v1:PickupInstruction>"
            "<v1:Address>"
            "<v1:Name>%(name)s</v1:Name>"
            "%(company)s"
            "<v1:StreetNumber>%(number)s</v1:StreetNumber>"
            "<v1:StreetName>%(street)s</v1:StreetName>"
            "%(street2)s"
            "<v1:City>%(city)s</v1:City>"
            "<v1:Province>%(province)s</v1:Province>"
            "<v1:Country>CA</v1:Country>"
            "<v1:PostalCode>%(postal)s</v1:PostalCode>"
            "<v1:PhoneNumber><v1:CountryCode>%(pc)s</v1:CountryCode>"
            "<v1:AreaCode>%(pa)s</v1:AreaCode><v1:Phone>%(pp)s</v1:Phone></v1:PhoneNumber>"
            "</v1:Address>"
            "<v1:ShipmentSummary><v1:ShipmentSummaryDetails><v1:ShipmentSummaryDetail>"
            "<v1:DestinationCode>DOM</v1:DestinationCode><v1:ModeOfTransport>%(mode)s</v1:ModeOfTransport>"
            "<v1:TotalPieces>%(pieces)s</v1:TotalPieces>"
            "<v1:TotalWeight><v1:Value>%(weight)s</v1:Value><v1:WeightUnit>lb</v1:WeightUnit></v1:TotalWeight>"
            "</v1:ShipmentSummaryDetail></v1:ShipmentSummaryDetails></v1:ShipmentSummary>"
            "%(emails)s"
            "</v1:%(tag)s>"
        ) % {
            "tag": tag,
            "account": _x((self.sudo().mh_puro_account or "").strip()),
            "date": values["date"].strftime("%Y-%m-%d"),
            "ready": _hhmm(values.get("ready")),
            "until": _hhmm(values.get("until")),
            "weight": weight,
            "location": location,
            "mode": "Ground" if values.get("ground") else "Air",
            "pieces": max(1, int(values.get("pieces") or 1)),
            "instructions": "<v1:AdditionalInstructions>%s</v1:AdditionalInstructions>" % _x(instructions[:100])
            if instructions else "",
            "name": _x(name),
            "company": "<v1:Company>%s</v1:Company>" % _x(company)
            if company and company.strip().lower() != name.strip().lower() else "",
            "number": _x(number or "0"),
            "street": _x((street or "-")[:35]),
            "street2": "<v1:StreetAddress2>%s</v1:StreetAddress2>" % _x(values["street2"][:25])
            if values.get("street2") else "",
            "city": _x(values.get("city") or ""),
            "province": _x((values.get("province") or "ON").upper()[:2]),
            "postal": _x(re.sub(r"\s", "", values.get("postal") or "").upper()),
            "pc": country, "pa": area, "pp": phone,
            "emails": "<v1:NotificationEmails><v1:NotificationEmail>%s</v1:NotificationEmail></v1:NotificationEmails>"
            % _x(values["email"]) if values.get("email") else "",
        }

    def _mh_puro_pickup_call(self, action, body):
        status, text = self._mh_puro_soap(
            PURO_PICKUP_PATH, action, body, version=PURO_PICKUP_VERSION, api="V1", ns="v1")
        try:
            root = ET.fromstring(text.encode("utf-8"))
        except ET.ParseError:
            raise UserError(_("Purolator answered HTTP %(s)s:\n%(t)s") % {"s": status, "t": _short(text)})
        return root, text

    def _mh_puro_schedule_pickup(self, values):
        """Book a Purolator pickup; returns (confirmation #, note)."""
        self.ensure_one()
        if not (self.sudo().mh_puro_account or "").strip():
            raise UserError(_("Enter the Purolator Billing Account # on the Courier Connections tab first."))
        root, text = self._mh_puro_pickup_call(
            "SchedulePickUp", self._mh_puro_pickup_body("SchedulePickUpRequest", values))
        errors = self._mh_puro_errors(root)
        number = ""
        for node in _children(root, "PickUpConfirmationNumber"):
            number = (node.text or "").strip()
            if number:
                break
        if errors or not number:
            raise UserError(_("Purolator did not book the pickup:\n%s") % ("\n".join(errors) or _short(text)))
        return number, ""

    def _mh_puro_void_pickup(self, number):
        self.ensure_one()
        body = ("<v1:VoidPickUpRequest><v1:PickUpConfirmationNumber>%s</v1:PickUpConfirmationNumber>"
                "</v1:VoidPickUpRequest>") % _x(number)
        root, text = self._mh_puro_pickup_call("VoidPickUp", body)
        errors = self._mh_puro_errors(root)
        voided = any((n.text or "").strip().lower() == "true" for n in _children(root, "PickUpVoided"))
        if errors or not voided:
            raise UserError(_("Purolator did not cancel pickup %(n)s:\n%(e)s") % {
                "n": number, "e": "\n".join(errors) or _short(text)})
        return True

    # ------------------------------------------------------------------
    # UPS
    # ------------------------------------------------------------------
    def _mh_ups_schedule_pickup(self, values):
        """Book a UPS on-call pickup; returns (PRN, note with UPS's charge)."""
        self.ensure_one()
        shipper = self._mh_ups_shipper()
        lines = [p for p in (values.get("street"), values.get("street2")) if p]
        service = re.sub(r"\D", "", values.get("service_code") or "11")[-3:].zfill(3)
        address = {
            "CompanyName": (values.get("name") or "-")[:27],
            "ContactName": (values.get("attention") or values.get("name") or "-")[:22],
            "AddressLine": [", ".join(lines)[:73] or "-"],
            "City": (values.get("city") or "")[:50],
            "StateProvince": (values.get("province") or "ON").upper()[:2],
            "PostalCode": re.sub(r"\s", "", values.get("postal") or "").upper(),
            "CountryCode": "CA",
            "ResidentialIndicator": "Y" if values.get("residential") else "N",
            "Phone": {"Number": re.sub(r"\D", "", values.get("phone") or self.partner_id.phone or "")[-10:] or "5555550100"},
        }
        if values.get("location"):
            address["PickupPoint"] = values["location"][:11]
        weight = min(max(float(values.get("weight") or 1.0), 0.1), 9999.0)
        request = {
            "Request": {"TransactionReference": {"CustomerContext": (values.get("reference") or "")[:512]}},
            "RatePickupIndicator": "Y",
            "Shipper": {"Account": {"AccountNumber": shipper, "AccountCountryCode": "CA"}},
            "PickupDateInfo": {
                "CloseTime": _hhmm(values.get("until")),
                "ReadyTime": _hhmm(values.get("ready")),
                "PickupDate": values["date"].strftime("%Y%m%d"),
            },
            "PickupAddress": address,
            "AlternateAddressIndicator": "Y" if values.get("alternate") else "N",
            "PickupPiece": [{
                "ServiceCode": service,
                "Quantity": str(max(1, int(values.get("pieces") or 1))),
                "DestinationCountryCode": (values.get("destination") or "CA").upper(),
                "ContainerCode": "01",
            }],
            "TotalWeight": {"Weight": "%.1f" % weight, "UnitOfMeasurement": "LBS"},
            "OverweightIndicator": "Y" if values.get("overweight") else "N",
            "PaymentMethod": "01",
            "ShippingLabelsAvailable": "Y",
        }
        if values.get("comments"):
            request["SpecialInstruction"] = values["comments"][:57]
        if values.get("email"):
            request["Notification"] = {"ConfirmationEmailAddress": values["email"][:50]}
        _logger.info("UPS pickup %s %s (%s)", address["PostalCode"], values["date"], self.sudo().mh_ups_environment)
        response = self._mh_ups_call(
            "POST", "/api/pickupcreation/%s/pickup" % UPS_API_VERSION, {"PickupCreationRequest": request})
        if response.status_code != 200:
            raise self._mh_ups_fail(_("pickup"), response)
        data = (self._mh_ups_json(response).get("PickupCreationResponse")) or {}
        prn = str(data.get("PRN") or "")
        if not prn:
            raise UserError(_("UPS did not return a pickup number:\n%s") % _short(response.text, 800))
        note = ""
        rate = data.get("RateResult") or {}
        total = rate.get("GrandTotalOfAllCharge") or rate.get("PreTaxTotalCharge")
        if total:
            note = _("UPS pickup charge %(t)s %(c)s") % {"t": total, "c": rate.get("CurrencyCode") or ""}
        return prn, note.strip()

    def _mh_ups_cancel_pickup(self, prn):
        self.ensure_one()
        response = None
        for attempt in range(2):
            headers = {
                "Authorization": "Bearer %s" % self._mh_ups_bearer(force=bool(attempt)),
                "Accept": "application/json",
                "transId": uuid.uuid4().hex[:32],
                "transactionSrc": "Odoo",
                "Prn": prn,
            }
            try:
                response = requests.delete(
                    self._mh_ups_base() + "/api/shipments/%s/pickup/02" % UPS_API_VERSION,
                    headers=headers, timeout=60)
            except requests.RequestException as err:
                raise UserError(_("Could not reach UPS: %s") % err)
            if response.status_code != 401:
                break
        if response.status_code != 200:
            raise self._mh_ups_fail(_("pickup cancel"), response)
        return True


class MhCourierPickup(models.Model):
    _name = "mh.courier.pickup"
    _description = "Courier Pickup"
    _order = "id desc"
    _rec_name = "number"

    company_id = fields.Many2one("res.company", required=True, index=True)
    picking_id = fields.Many2one("stock.picking", string="Delivery", index=True, ondelete="set null")
    courier = fields.Selection([("purolator", "Purolator"), ("ups", "UPS")], required=True)
    label_ref = fields.Char(string="Label", index=True)
    environment = fields.Selection([("test", "Test"), ("production", "Production")])
    number = fields.Char(string="Pickup #")
    pickup_date = fields.Date(string="Pickup Date")
    pickup_window = fields.Char(string="Window")
    pickup_where = fields.Char(string="Pickup At")
    note = fields.Char()
    state = fields.Selection([("booked", "Booked"), ("cancelled", "Cancelled")], default="booked", required=True)

    def _mh_pickup_summary(self):
        self.ensure_one()
        return _("%(c)s #%(n)s on %(d)s %(w)s at %(a)s") % {
            "c": dict(self._fields["courier"].selection).get(self.courier),
            "n": self.number,
            "d": self.pickup_date.strftime("%a %b %d") if self.pickup_date else "",
            "w": self.pickup_window or "",
            "a": self.pickup_where or "",
        }

    def _mh_cancel(self):
        for pickup in self.filtered(lambda p: p.state == "booked"):
            company = pickup.company_id
            if pickup.courier == "purolator":
                company._mh_puro_void_pickup(pickup.number)
            else:
                company._mh_ups_cancel_pickup(pickup.number)
            pickup.state = "cancelled"
        return True
