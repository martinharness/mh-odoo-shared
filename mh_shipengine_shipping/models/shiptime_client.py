"""Shared shipment-request builder for the direct courier connections.

ShipTime is retired (Nov 2026). What is left here is the request format the
couriers' code was built on: the rate wizard and website checkout describe a
shipment as a ShipTime-shaped dict (from / to addresses, IMPERIAL line items),
and the Purolator, Canada Post, Loomis and UPS connections read that dict.

The old ShipTime entry points stay as stubs because the courier connections
override them (they call super() for anything that is not theirs):

  * _mh_shiptime_get_quotes      -> no quotes (shiptime_retired.py rates)
  * _mh_shiptime_create_shipment -> error
  * _mh_shiptime_label_pdf       -> no PDF
  * _mh_shiptime_cancel_shipment -> error (old ShipTime labels are voided on
                                    the ShipTime website)

Technical names keep the historical ``mh_shipengine`` / ``mh_shiptime``
prefixes: renaming them would drop data on upgrade.
"""

import re
import unicodedata

from odoo import _, fields, models
from odoo.exceptions import UserError

_GRAMS_PER_UNIT = {
    "pound": 453.59237,
    "kilogram": 1000.0,
    "ounce": 28.349523125,
    "gram": 1.0,
}
_INCHES_PER_UNIT = {
    "inch": 1.0,
    "centimeter": 1 / 2.54,
}


def _retired():
    return _(
        "ShipTime has been retired - Purolator, Canada Post, Loomis and UPS run on their "
        "own connections (Company > Courier Connections). A label bought through ShipTime "
        "before the switch can only be voided on the ShipTime website."
    )


def _clip(value, length):
    value = (value or "").strip()
    return value[:length]


def _strip_accents(value):
    """Montréal -> Montreal: couriers' address checks have no accents."""
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", value or "") if not unicodedata.combining(ch)
    )


class ResCompany(models.Model):
    _inherit = "res.company"

    # ------------------------------------------------------------------
    # shipment request (the shape every courier connection reads)
    # ------------------------------------------------------------------
    def _mh_shiptime_phone(self, partner):
        """'NNN NNN NNNN' for Canada / USA. Falls back to the company phone,
        because couriers refuse an address without one."""
        self.ensure_one()

        def normalise(raw, country_code):
            raw = (raw or "").strip()
            if not raw:
                return ""
            digits = re.sub(r"\D", "", raw)
            if country_code in ("CA", "US", ""):
                if len(digits) == 11 and digits.startswith("1"):
                    digits = digits[1:]
                if len(digits) == 10:
                    return "%s %s %s" % (digits[:3], digits[3:6], digits[6:])
                return ""
            return raw[:15] if len(digits) >= 7 else ""

        country = (partner.country_id.code or "").upper() if partner else ""
        candidates = []
        if partner:
            candidates += [partner.phone]
            if "mobile" in partner._fields:
                candidates.append(partner.mobile)
            if partner.parent_id:
                candidates.append(partner.parent_id.phone)
        for raw in candidates:
            phone = normalise(raw, country)
            if phone:
                return phone
        company_partner = self.partner_id
        return normalise(company_partner.phone, (company_partner.country_id.code or "").upper()) or "555 555 0100"

    def _mh_shiptime_address(self, partner):
        self.ensure_one()
        company_name = partner.parent_id.name if partner.parent_id else (partner.name or "")
        attention = partner.name or partner.display_name or company_name or "Receiving"
        if len(attention.strip()) < 2:
            attention = company_name or "Receiving"
        address = {
            "companyName": _clip(company_name or attention, 40),
            "streetAddress": _clip(partner.street, 50),
            "city": _strip_accents(_clip(partner.city, 40)),
            "countryCode": (partner.country_id.code or "").upper(),
            "state": partner.state_id.code or "",
            "postalCode": _clip(partner.zip, 10),
            "attention": _clip(attention, 40),
            "phone": self._mh_shiptime_phone(partner),
            "residential": False,
        }
        if partner.street2:
            address["streetAddress2"] = _clip(partner.street2, 35)
        if partner.email:
            address["email"] = _clip(partner.email, 40)
        return address

    def _mh_shiptime_line_items(self, packages):
        """The module's package dicts -> IMPERIAL line items.

        ``packages``: {"weight": {"value", "unit"}, "dimensions": {"unit", "length", "width", "height"}}
        """
        self.ensure_one()
        items = []
        for package in packages or []:
            weight = package.get("weight") or {}
            dims = package.get("dimensions") or {}
            w_unit = weight.get("unit") or self.mh_shipengine_weight_unit or "pound"
            d_unit = dims.get("unit") or self.mh_shipengine_dimension_unit or "inch"
            grams = float(weight.get("value") or 0.0) * _GRAMS_PER_UNIT.get(w_unit, 453.59237)
            pounds = round(grams / _GRAMS_PER_UNIT["pound"], 3) or 0.1
            factor = _INCHES_PER_UNIT.get(d_unit, 1.0)

            def inches(key):
                return round(max(float(dims.get(key) or 0.0) * factor, 1.0), 1)

            item = {
                "length": inches("length"),
                "width": inches("width"),
                "height": inches("height"),
                "weight": max(pounds, 0.1),
            }
            reference = (package.get("label_messages") or {}).get("reference1")
            if reference:
                item["description"] = _clip(reference, 35)
            items.append(item)
        return items

    def _mh_shiptime_rate_request(self, ship_from, ship_to, packages):
        self.ensure_one()
        return {
            "from": self._mh_shiptime_address(ship_from),
            "to": self._mh_shiptime_address(ship_to),
            "packageType": "PACKAGE",
            "lineItems": self._mh_shiptime_line_items(packages),
            "unitOfMeasurement": "IMPERIAL",
            "shipDate": fields.Date.to_string(fields.Date.context_today(self)),
        }

    # ------------------------------------------------------------------
    # retired ShipTime entry points (overridden by the courier connections)
    # ------------------------------------------------------------------
    def _mh_shiptime_request(self, *args, **kwargs):
        raise UserError(_retired())

    def _mh_shiptime_get_quotes(self, rate_request):
        return [], []

    def _mh_shiptime_check_labels_allowed(self):
        return True

    def _mh_shiptime_create_shipment(self, rate_request, carrier_id, service_id, ref1="", ref2=""):
        raise UserError(_retired())

    def _mh_shiptime_label_pdf(self, ship_id):
        return b""

    def _mh_shiptime_cancel_shipment(self, ship_id):
        raise UserError(_retired())
