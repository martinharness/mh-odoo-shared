"""MH Shipping screen: split the estimated weight into boxes, and SFH handling.

The screen used to open with ONE package holding everything (e.g. 17.12 kg
of goods plus a 9 kg SFH package = one 26.12 kg box).
While the packages are still the automatic estimate (nobody typed a weight or
size), they are now built like this:

* the delivery's items are packed into as few boxes of at most 14 kg as
  possible, spread evenly (17.12 kg -> two boxes of about 8.6 kg). A line sold
  by the foot (Biothane) stays whole; a line of separate units (each) is split
  unit by unit when it would not fit; an item heavier than 14 kg on its own is
  its own box;
* the SFH board's Harness Hardware package (first shipment only) is its own
  "Hardware Box" when it is over 5 kg; a lighter one is packed with the items.

Packages typed in by hand are kept exactly as before, and Reset Weight goes
back to the automatic boxes.

Handling starts at $4.50 instead of $2.00 when the order has SFH (an SFH board
entry or an SFH order line). It can still be changed on the screen.
"""

import math

from odoo import api, models

MH_BOX_LIMIT_KG = 14.0
MH_SFH_OWN_BOX_KG = 5.0
MH_MAX_UNIT_PIECES = 500


def mh_pack_boxes(pieces, cap):
    """Pack piece weights into as few boxes of at most ``cap`` as possible,
    spreading the weight evenly. Pieces heavier than ``cap`` get a box each."""
    big = [p for p in pieces if p > cap + 1e-9]
    rest = sorted((p for p in pieces if p <= cap + 1e-9), reverse=True)
    boxes = []
    if rest:
        count = max(1, int(math.ceil(sum(rest) / cap - 1e-9)))
        while True:
            loads = [0.0] * count
            for piece in rest:
                index = min(range(count), key=lambda i: loads[i])
                loads[index] += piece
            if max(loads) <= cap + 1e-9 or count >= len(rest):
                break
            count += 1
        boxes = [load for load in loads if load > 0]
    return big + boxes


class MhShipEngineWizardAutoBoxes(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    # System parameters (Settings > Technical > System Parameters):
    #   mh_shipengine_shipping.box_limit_kg          (default 14)
    #   mh_shipengine_shipping.sfh_own_box_kg        (default 5)
    #   mh_shipengine_shipping.sfh_handling_charge   (default 4.50)
    @property
    def MH_SFH_HANDLING_CHARGE(self):
        return self._mh_float_param("sfh_handling_charge", 4.5)

    def _mh_box_limit_kg(self):
        return self._mh_float_param("box_limit_kg", MH_BOX_LIMIT_KG) or MH_BOX_LIMIT_KG

    def _mh_sfh_own_box_kg(self):
        return self._mh_float_param("sfh_own_box_kg", MH_SFH_OWN_BOX_KG)

    # ------------------------------------------------------------------
    # handling
    # ------------------------------------------------------------------
    @api.model
    def _mh_order_has_sfh(self, order):
        if not order:
            return False
        if "amh.sfh.entry" in self.env:
            Entry = self.env["amh.sfh.entry"].sudo()
            domain = [("sale_order_id", "=", order.id)]
            if "dismissed" in Entry._fields:
                domain.append(("dismissed", "=", False))
            if Entry.search_count(domain):
                return True
        return any((line.product_id.default_code or "").upper() == "SFH" for line in order.order_line)

    def _mh_apply_sfh_handling(self):
        """$4.50 instead of the standard $2.00 when the order has SFH."""
        for wizard in self:
            if wizard.has_active_label:
                continue
            if wizard.handling_charge != wizard.MH_DEFAULT_HANDLING_CHARGE:
                continue
            if wizard._mh_order_has_sfh(wizard.sale_order_id):
                wizard.handling_charge = wizard.MH_SFH_HANDLING_CHARGE

    # ------------------------------------------------------------------
    # boxes
    # ------------------------------------------------------------------
    def _mh_weight_from_kg(self, company, kilos):
        grams = company._MH_WEIGHT_UNIT_GRAMS
        return kilos * 1000.0 / grams.get(company.mh_shipengine_weight_unit or "pound", 1000.0)

    def _mh_item_sources(self):
        """(product, quantity in the product's unit) for what this box holds."""
        self.ensure_one()
        picking = self.picking_id
        if picking:
            return [(move.product_id, move.product_qty)
                    for move in picking.move_ids if move.state != "cancel"]
        order = self.sale_order_id
        sources = []
        for line in order.order_line if order else []:
            if line.display_type or ("is_delivery" in line._fields and line.is_delivery):
                continue
            sources.append((line.product_id, line.product_qty))
        return sources

    def _mh_item_pieces(self, company):
        """Item weights (company shipping unit) that are packed as one piece."""
        cap = self._mh_weight_from_kg(company, self._mh_box_limit_kg())
        unit_uom = self.env.ref("uom.product_uom_unit", raise_if_not_found=False)
        pieces = []
        for product, quantity in self._mh_item_sources():
            if not product or product.type == "service" or product.default_code == "MH-SHIPENGINE-SHIPPING":
                continue
            weight = company._mh_shipengine_weight_to_setting((product.weight or 0.0) * (quantity or 0.0))
            if weight <= 0:
                continue
            whole = quantity >= 1 and abs(quantity - round(quantity)) < 1e-6
            by_unit = unit_uom and product.uom_id == unit_uom
            units = int(round(quantity)) if whole else 0
            if weight <= cap or not by_unit or not whole or units < 2 or units > MH_MAX_UNIT_PIECES:
                pieces.append(weight)
                continue
            pieces.extend([weight / units] * units)
        return pieces

    def _mh_auto_boxes(self):
        """Replace the packages with the automatic boxes. False when there is
        nothing to weigh (the caller keeps its own default then)."""
        self.ensure_one()
        order = self.sale_order_id
        company = order.company_id if order else self.company_id
        if not company:
            return False
        pieces = self._mh_item_pieces(company)
        outbound = not (self.picking_id and self.picking_id.picking_type_code == "incoming")
        sfh_kg = self._mh_sfh_weight_kg() if outbound and self._mh_is_first_shipment() else 0.0
        hardware = 0.0
        if sfh_kg > self._mh_sfh_own_box_kg():
            hardware = self._mh_weight_from_kg(company, sfh_kg)
        elif sfh_kg:
            pieces.append(self._mh_weight_from_kg(company, sfh_kg))
        if not pieces and not hardware:
            return False

        boxes = mh_pack_boxes(pieces, self._mh_weight_from_kg(company, self._mh_box_limit_kg()))
        values = []
        for index, load in enumerate(boxes, start=1):
            values.append({"name": "Package %s" % index, "weight": load})
        if hardware:
            values.append({"name": "Hardware Box", "weight": hardware})

        self.package_line_ids.unlink()
        Package = self.env["mh.shipengine.wizard.package"]
        for sequence, vals in enumerate(values, start=1):
            Package.create(dict(
                vals,
                wizard_id=self.id,
                sequence=sequence * 10,
                length=5.0,
                width=5.0,
                height=5.0,
                weight=round(max(vals["weight"], 0.001), 3),
                mh_manual=False,
            ))
        return True

    def _mh_refresh_auto_boxes(self):
        """Rebuild the boxes while they are still the automatic estimate."""
        for wizard in self:
            if wizard.has_active_label:
                continue
            if any(wizard.package_line_ids.mapped("mh_manual")):
                continue
            wizard._mh_auto_boxes()

    def _mh_new_auto_package(self):
        if not self._mh_auto_boxes():
            return super()._mh_new_auto_package()
        return None

    def action_mh_reset_weight(self):
        self.ensure_one()
        if self.has_active_label:
            return False
        if not self._mh_auto_boxes():
            return super().action_mh_reset_weight()
        self.rate_line_ids.unlink()
        if "missing_rate_ids" in self._fields:
            self.missing_rate_ids.unlink()
        self.error_message = False
        return False


class SaleOrderMhAutoBoxes(models.Model):
    _inherit = "sale.order"

    def action_mh_shipengine_open(self):
        action = super().action_mh_shipengine_open()
        wizard = self.env["mh.shipengine.wizard"].browse((action or {}).get("res_id")).exists()
        wizard._mh_refresh_auto_boxes()
        wizard._mh_apply_sfh_handling()
        return action


class StockPickingMhAutoBoxes(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_open(self):
        action = super().action_mh_shipengine_open()
        if isinstance(action, dict):
            wizard = self.env["mh.shipengine.wizard"].browse(action.get("res_id")).exists()
            wizard._mh_refresh_auto_boxes()
            wizard._mh_apply_sfh_handling()
        return action
