"""MH Shipping screen without ShipTime.

* Default package dimensions follow the company unit: a 12 x 8 x 6 in box
  (30 x 20 x 15 cm). The old seeds (5 x 5 x 5, 12 x 8 x 6 meant as inches)
  are replaced when a user did not type them.
* "Services With No Rate" is worked out from the couriers' own replies (the
  quotes Get Rates just fetched - no extra call): a courier that quoted other
  services just doesn't offer that one for this shipment; a courier that
  quoted nothing either doesn't serve the destination (Purolator and Loomis
  are Canada-only here, DHL Express US / international only) or sent an
  error, which is shown.
"""

import logging

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

# Standard starting box: 12 x 8 x 6 in, expressed in the company's unit.
_DEFAULT_BOX = {
    "inch": (12.0, 8.0, 6.0),
    "centimeter": (30.0, 20.0, 15.0),
}
# Old hard-coded seeds that are replaced when they were not typed by a user.
_OLD_SEED_DIMS = {(5.0, 5.0, 5.0), (12.0, 8.0, 6.0)}


class MhShipTimeMissingRate(models.TransientModel):
    _name = "mh.shiptime.missing.rate"
    _description = "Rate-shop service with no rate"
    _order = "sequence, id"

    wizard_id = fields.Many2one("mh.shipengine.wizard", required=True, ondelete="cascade")
    sequence = fields.Integer(default=10)
    carrier_name = fields.Char(string="Carrier", readonly=True)
    service_name = fields.Char(string="Service", readonly=True)
    reason = fields.Char(string="Reason", readonly=True)


class MhShipEngineWizardNoShipTime(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    missing_rate_ids = fields.One2many(
        "mh.shiptime.missing.rate",
        "wizard_id",
        string="Services With No Rate",
    )

    # ------------------------------------------------------------------
    # header: the full ship-to address
    # ------------------------------------------------------------------
    @api.depends("sale_order_id", "picking_id")
    def _compute_mh_choice(self):
        super()._compute_mh_choice()
        for wizard in self:
            ship_to = wizard.sale_order_id.partner_shipping_id
            if not ship_to:
                continue
            wizard.mh_ship_to = ", ".join(part for part in (
                ship_to.street,
                ship_to.street2,
                ship_to.city,
                ship_to.state_id.code,
                ship_to.zip,
                ship_to.country_id.code,
            ) if part)

    # ------------------------------------------------------------------
    # the form's Save keeps the packages on the order, like Get Rates does
    # ------------------------------------------------------------------
    def write(self, vals):
        result = super().write(vals)
        if "package_line_ids" in vals and not self.env.context.get("mh_no_package_save"):
            for wizard in self:
                if wizard.sale_order_id and wizard.package_line_ids and not wizard.has_active_label:
                    wizard.with_context(mh_no_package_save=True)._save_packages_to_order()
        return result

    def action_get_rates(self):
        self.missing_rate_ids.unlink()
        result = super().action_get_rates()
        for wizard in self:
            try:
                wizard._mh_shiptime_fill_missing_rates()
            except Exception:  # noqa: BLE001 - the no-rate list must never block rating
                _logger.exception("Could not build the no-rate list")
        return result

    # ------------------------------------------------------------------
    # default package dimensions in the company's unit
    # ------------------------------------------------------------------
    def _mh_shiptime_default_box(self, company=None):
        company = company or self.company_id or self.env.company
        unit = company.mh_shipengine_dimension_unit or "inch"
        return _DEFAULT_BOX.get(unit, _DEFAULT_BOX["inch"])

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order = self.env["sale.order"].browse(self.env.context.get("default_sale_order_id"))
        commands = res.get("package_line_ids")
        if not order or not commands:
            return res
        length, width, height = self._mh_shiptime_default_box(order.company_id)
        for command in commands:
            if not (isinstance(command, (list, tuple)) and len(command) == 3 and command[0] == 0):
                continue
            vals = command[2]
            if vals.get("mh_manual"):
                continue
            dims = (float(vals.get("length") or 0), float(vals.get("width") or 0), float(vals.get("height") or 0))
            if dims in _OLD_SEED_DIMS:
                vals.update({"length": length, "width": width, "height": height})
        return res

    def _mh_shipengine_ensure_default_package_line(self):
        res = super()._mh_shipengine_ensure_default_package_line()
        for wizard in self:
            length, width, height = wizard._mh_shiptime_default_box()
            for line in wizard.package_line_ids:
                if line.mh_manual:
                    continue
                if (line.length, line.width, line.height) in _OLD_SEED_DIMS:
                    line.write({"length": length, "width": width, "height": height, "mh_manual": False})
        return res

    # ------------------------------------------------------------------
    # services that came back without a rate
    # ------------------------------------------------------------------
    def _mh_shiptime_fill_missing_rates(self):
        self.ensure_one()
        company = self.company_id
        services = company.mh_shipengine_service_ids.filtered(
            lambda s: s.active
            and s.include_in_rate_shop
            and s.carrier_id.active
            and s.carrier_id.include_in_rate_shop
        )
        if not services:
            return
        quotes, messages = company._mh_shiptime_all_quotes(self._build_rate_request())
        shown = {(line.carrier_code or "", line.service_code or "") for line in self.rate_line_ids}
        destination = ((self._build_rate_request().get("to") or {}).get("countryCode") or "").upper()

        def family(code):
            code = (code or "").lower()
            for prefix in ("purolator", "canada_post", "loomis", "ups", "dhl"):
                if code.startswith(prefix):
                    return prefix
            return code

        quoted_families = {family(q.get("carrier_code")) for q in quotes}
        rows = []
        for service in services.sorted(lambda s: (s.carrier_id.name or "", s.name or "")):
            fam = family(service.carrier_code)
            if any(family(c) == fam and code == (service.service_code or "") for c, code in shown):
                continue
            code = (service.service_code or "").upper()
            if fam == "canada_post" and destination and (
                (code.startswith("DOM.") and destination != "CA")
                or (code.startswith("USA.") and destination != "US")
                or (code.startswith("INT.") and destination in ("CA", "US"))
            ):
                continue  # a Canada Post service for another destination
            if fam == "dhl" and destination == "CA":
                continue  # DHL Express is not rated inside Canada
            label = service.carrier_id.name or service.carrier_code or ""
            if fam in quoted_families:
                reason = _("%s quoted other services but not this one - not offered for this "
                           "shipment (destination, size or weight).") % label
            elif fam in ("purolator", "loomis") and destination and destination != "CA":
                reason = _("%s is only connected for shipments inside Canada.") % label
            else:
                related = [m for m in messages if label and label.lower().split()[0] in str(m).lower()]
                reason = _("No rate from %s.") % label
                if related:
                    reason = "%s %s" % (reason, " | ".join(str(m) for m in related))
            rows.append((0, 0, {
                "sequence": len(rows) + 1,
                "carrier_name": label,
                "service_name": service.name,
                "reason": reason[:500],
            }))
        if rows:
            self.write({"missing_rate_ids": rows})
