"""Canadian postal codes in one shape: 'V0K 1X2'.

ShipTime checks the destination postal code against
^(?!.*[DFIOQU])[A-VXY][0-9][A-Z] ?[0-9][A-Z][0-9]$ and refuses the whole rate
request otherwise (HTTP 400, "RateRequest/To PostalCode is invalid"), so the
checkout shows no couriers at all. On 2026-11-05 that was the whole story behind
"no shipping options" for Trail Connection ('V0k1x2') and Hector Garcia
('l8e2g9'): lowercase letters typed into the address form.

The same clean-up runs in two places:

  * on what is SENT to ShipTime (from and to addresses), so an address that is
    still messy in Odoo is rated anyway;
  * when a Canadian contact is created or saved (website checkout, portal,
    back office), so the address on labels, invoices and the contact is tidy.

The clean-up uppercases, drops spaces / dashes / dots and puts the space back
after the third character. Where a digit position holds a look-alike letter
(N0B typed as 'NOB', 'T0C' as 'TOC', 1 as I or L) it is read as the digit -
only when the result is then a valid Canadian postal code. Anything that still
is not one (a US zip under Canada, 'ONTARIO', ...) is left exactly as typed.
"""

import re

from odoo import api, models

_CA_POSTAL = re.compile(r"^(?!.*[DFIOQU])[A-VXY][0-9][A-Z] [0-9][A-Z][0-9]$")
# Look-alike letters typed where Canada Post puts a digit (positions 2, 4, 6).
_DIGIT_LOOKALIKE = {"O": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2"}


def mh_format_ca_postal(value):
    """'V0K 1X2' for anything that reads as a Canadian postal code, else None."""
    if not value:
        return None
    raw = re.sub(r"[\s\-.]", "", str(value)).upper()
    if len(raw) != 6:
        return None
    chars = list(raw)
    for i in (1, 3, 5):
        chars[i] = _DIGIT_LOOKALIKE.get(chars[i], chars[i])
    formatted = "%s %s" % ("".join(chars[:3]), "".join(chars[3:]))
    return formatted if _CA_POSTAL.match(formatted) else None


class ResCompany(models.Model):
    _inherit = "res.company"

    def _mh_shiptime_address(self, partner):
        address = super()._mh_shiptime_address(partner)
        if (address.get("countryCode") or "").upper() == "CA":
            formatted = mh_format_ca_postal(address.get("postalCode"))
            if formatted:
                address["postalCode"] = formatted
        return address


class ResPartner(models.Model):
    _inherit = "res.partner"

    def _mh_is_canada(self, country_id):
        if not country_id:
            return False
        return (self.env["res.country"].browse(country_id).code or "").upper() == "CA"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("zip") and self._mh_is_canada(vals.get("country_id")):
                vals["zip"] = mh_format_ca_postal(vals["zip"]) or vals["zip"]
        return super().create(vals_list)

    def write(self, vals):
        if "zip" not in vals and "country_id" not in vals:
            return super().write(vals)
        if "country_id" in vals:
            to_canada = self._mh_is_canada(vals.get("country_id"))
            if "zip" in vals and vals["zip"] and to_canada:
                vals = dict(vals, zip=mh_format_ca_postal(vals["zip"]) or vals["zip"])
            result = super().write(vals)
            if to_canada and "zip" not in vals:
                self._mh_format_own_ca_postal()
            return result
        # zip changes, country unchanged: depends on each record's country
        canadian = self.filtered(lambda p: (p.country_id.code or "").upper() == "CA")
        formatted = mh_format_ca_postal(vals["zip"]) if vals.get("zip") else None
        if not canadian or not formatted or formatted == vals["zip"]:
            return super().write(vals)
        others = self - canadian
        result = super(ResPartner, canadian).write(dict(vals, zip=formatted))
        if others:
            result = super(ResPartner, others).write(vals) and result
        return result

    def _mh_format_own_ca_postal(self):
        for partner in self:
            formatted = mh_format_ca_postal(partner.zip)
            if formatted and formatted != partner.zip:
                super(ResPartner, partner).write({"zip": formatted})
