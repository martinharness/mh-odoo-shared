"""Loomis pickups (LShip USSAddonsService: getPickupDay, schedulePickup,
cancelPickup).

A direct Loomis label can have a driver pickup booked from the MH Shipping
screen ("Schedule Pickup" on the label card). The pickup goes to the address
on the label: for an inbound label (Inbound / swap from-to) that is the
customer's address, so Loomis collects the parcel there and brings it to us.

The pickup address, parcel count and weight are read back from Loomis's own
processShipment answer kept on the Loomis Shipments record, so they always
match the label. Loomis emails a confirmation to the address given.

Loomis's note on schedulePickup: an account is tied to one pickup address;
booking pickups at other addresses may need the Loomis Servicedesk to allow
it on the account. If Loomis refuses, its message is shown as is.

Production uses the live USSAddonsService URL: by default the live Business
URL with USSBusinessService replaced by USSAddonsService (same host and path,
as Loomis publishes them), or the Live Addons URL when entered.
"""

import logging
from datetime import datetime
from xml.etree import ElementTree as ET

from odoo import _, fields, models
from odoo.exceptions import UserError

from . import loomis_direct as ld

_logger = logging.getLogger(__name__)

ld.NS.setdefault("addons", ("http://ws.addons.uss.transforce.ca", "http://ws.addons.uss.transforce.ca/xsd"))
ld.LOOMIS_SANDBOX.setdefault(
    "addons",
    "https://sandbox.loomis-express.com/axis2/services/USSAddonsService.USSAddonsServiceHttpsSoap12Endpoint/",
)


def _hhmm(value):
    """8.5 -> '0830'."""
    value = max(0.0, min(float(value or 0.0), 23.99))
    hours = int(value)
    minutes = int(round((value - hours) * 60))
    if minutes == 60:
        hours, minutes = hours + 1, 0
    return "%02d%02d" % (hours, minutes)


class ResCompanyLoomisPickup(models.Model):
    _inherit = "res.company"

    mh_loomis_addons_url = fields.Char(
        string="Loomis Live Addons URL", copy=False, groups="base.group_system",
        help="Production only, optional: the live USSAddonsService (SOAP 1.2) URL used to book "
        "pickups. Empty = the live Business URL with USSBusinessService replaced by USSAddonsService.")

    def _mh_loomis_url(self, service):
        if service != "addons":
            return super()._mh_loomis_url(service)
        company = self.sudo()
        if company.mh_loomis_environment != "production":
            return ld.LOOMIS_SANDBOX["addons"]
        url = (company.mh_loomis_addons_url or "").strip()
        if url:
            return url
        business = super()._mh_loomis_url("business")
        if "USSBusinessService" not in business:
            raise UserError(_(
                "Enter the Loomis Live Addons URL on the Courier Connections tab to book pickups."))
        return business.replace("USSBusinessService", "USSAddonsService")

    def _mh_loomis_pickup_days(self, postal_code, from_day=None, days=7):
        """Dates Loomis can pick up at this postal code (list of date)."""
        self.ensure_one()
        from_day = from_day or self._mh_loomis_local_now().date()
        result = self._mh_loomis_call(
            "addons", "getPickupDay",
            "<xsd:from_date>%s</xsd:from_date><xsd:num_of_days>%s</xsd:num_of_days>{password}"
            "<xsd:postal_code>%s</xsd:postal_code><xsd:shipper_num>%s</xsd:shipper_num>{user_id}" % (
                from_day.strftime("%Y%m%d"), int(days), ld._x(ld._postal(postal_code)),
                ld._x(self._mh_loomis_shipper())))
        found = []
        for node in result:
            if ld._local(node.tag) == "day" and (node.text or "").strip():
                try:
                    found.append(datetime.strptime(node.text.strip()[:8], "%Y%m%d").date())
                except ValueError:
                    continue
        return sorted(found)

    def _mh_loomis_cutoff_time(self, postal_code):
        """Loomis's same-day booking cut-off for a postal code ('1400'), or ''."""
        self.ensure_one()
        try:
            result = self._mh_loomis_call(
                "addons", "getCutoffTime",
                "<xsd:postal_code>%s</xsd:postal_code>" % ld._x(ld._postal(postal_code)), timeout=30)
        except UserError:
            return ""
        return ld._text(result, "cutoff_time")

    def _mh_loomis_schedule_pickup(self, values):
        """values: dict with the Pickup fields (address, pickup_date as date,
        ready_time / closing_time as float hours, number_of_parcels, weight,
        comments, pickup_location, pickup_email ...). Returns the Loomis
        confirmation id."""
        self.ensure_one()
        el = {}

        def add(name, value):
            if value not in (None, "", False):
                el[name] = "<xsd1:%s>%s</xsd1:%s>" % (name, ld._x(value), name)

        add("closing_time", _hhmm(values.get("closing_time")))
        add("collect", "false")
        add("comments", ld._clip(values.get("comments"), 130))
        add("courier", "L")
        add("number_of_parcels", max(1, min(int(values.get("number_of_parcels") or 1), 99)))
        add("pickup_address_line_1", ld._clip(values.get("pickup_address_line_1"), 40) or "-")
        add("pickup_address_line_2", ld._clip(values.get("pickup_address_line_2"), 40))
        add("pickup_attention", ld._clip(values.get("pickup_attention"), 40))
        add("pickup_city", ld._clip(values.get("pickup_city"), 40))
        add("pickup_date", values["pickup_date"].strftime("%Y%m%d"))
        add("pickup_email", ld._clip(values.get("pickup_email") or self.email, 100))
        add("pickup_location", ld._clip(values.get("pickup_location"), 130))
        add("pickup_name", ld._clip(values.get("pickup_name"), 40) or "-")
        add("pickup_phone", ld._digits_phone(values.get("pickup_phone") or self.partner_id.phone))
        add("pickup_postal_code", ld._postal(values.get("pickup_postal_code")))
        add("pickup_province", (values.get("pickup_province") or "ON").upper()[:2])
        add("ready_time", _hhmm(values.get("ready_time")))
        add("shipper_num", self._mh_loomis_shipper())
        add("unit_of_measure", "L")
        add("weight", "%.1f" % min(max(float(values.get("weight") or 1.0), 0.1), 999.9))
        pickup = "".join(el[k] for k in sorted(el))
        _logger.info("Loomis schedulePickup %s %s (%s)", values.get("pickup_postal_code"),
                     values["pickup_date"], self.sudo().mh_loomis_environment)
        result = self._mh_loomis_call(
            "addons", "schedulePickup",
            "<xsd:disable_email_notification>false</xsd:disable_email_notification>"
            "{password}<xsd:pickup>%s</xsd:pickup>{user_id}" % pickup, timeout=60)
        nodes = ld._iter(result, "pickup")
        number = ld._text(nodes[0], "id") if nodes else ""
        if not number or number in ("0", "-1"):
            raise UserError(_("Loomis did not return a pickup confirmation number:\n%s") % ld._short(
                ET.tostring(result, "unicode"), 800))
        return number

    def _mh_loomis_cancel_pickup(self, number):
        self.ensure_one()
        self._mh_loomis_call("addons", "cancelPickup", "<xsd:id>%s</xsd:id>{password}{user_id}" % ld._x(number))
        return True


class MhLoomisShipmentPickup(models.Model):
    _inherit = "mh.loomis.shipment"

    pickup_number = fields.Char(string="Pickup #", copy=False)
    pickup_date = fields.Date(string="Pickup Date", copy=False)
    pickup_window = fields.Char(string="Pickup Window", copy=False)
    pickup_where = fields.Char(string="Pickup At", copy=False)
    pickup_state = fields.Selection(
        [("booked", "Booked"), ("cancelled", "Cancelled")], string="Pickup", copy=False)

    def _mh_label_details(self):
        """Pickup address, parcel count and weight from Loomis's
        processShipment answer: dict, empty when it cannot be read."""
        self.ensure_one()
        raw = self.raw_response or ""
        if not raw:
            return {}
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return {}
        ships = ld._iter(root, "shipment")
        ship = ships[0] if ships else None
        if ship is None:
            return {}
        details = {name: ld._text(ship, name) for name in (
            "pickup_name", "pickup_address_line_1", "pickup_address_line_2", "pickup_address_line_3",
            "pickup_city", "pickup_province", "pickup_postal_code", "pickup_phone", "pickup_email",
        )}
        packages = [n for n in ship if ld._local(n.tag) == "packages"]
        details["number_of_parcels"] = len(packages) or 1
        details["weight"] = round(sum(ld._float(ld._text(p, "reported_weight")) for p in packages), 1)
        return details

    def _mh_pickup_summary(self):
        self.ensure_one()
        if self.pickup_state != "booked":
            return ""
        return _("#%(n)s on %(d)s %(w)s at %(a)s") % {
            "n": self.pickup_number,
            "d": self.pickup_date.strftime("%a %b %d") if self.pickup_date else "",
            "w": self.pickup_window or "",
            "a": self.pickup_where or "",
        }


def pickup_window(ready, closing):
    """(9.0, 17.0) -> '09:00-17:00'."""
    def fmt(value):
        text = _hhmm(value)
        return "%s:%s" % (text[:2], text[2:])
    return "%s-%s" % (fmt(ready), fmt(closing))
