"""Split a heavy checkout cart into several boxes before asking ShipTime.

Checkout (and Add Shipping on a quotation) used to rate the whole cart as ONE
12 x 8 x 6 package. Couriers cap a single piece (UPS / Purolator / Loomis
150 lb, Canada Post 30 kg), so a big cart got "Item # 0 type PACKAGE too heavy"
and no rates at all (e.g. a cart of heavy
items sent as one 186 lb piece).

When the cart is over the box limit (system parameter
mh_shipengine_shipping.max_package_lb, default 50 lb) it is packed into boxes
of at most that weight:

  * each unit stays whole - a unit that is heavier than the limit on its own
    (6024, ~1000 lb) is its own piece, and ShipTime will still say it is too
    heavy; that cart needs a freight quote;
  * a line with a fractional quantity (feet of Biothane, ...) is not cut up;
  * units are packed heaviest first into the first box they fit.

Packages entered by hand on the order (mh_shipengine_package_ids) are used
exactly as entered, as before. More than MAX_BOXES boxes is not a parcel
shipment, so the cart is then rated as before (and ShipTime refuses it).
"""

import logging
import math

from odoo import models

from .shiptime_client import _GRAMS_PER_UNIT

_logger = logging.getLogger(__name__)

MAX_PACKAGE_PARAM = "mh_shipengine_shipping.max_package_lb"
DEFAULT_MAX_PACKAGE_LB = 50.0
MAX_BOXES = 30


class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    def _mh_max_package_weight(self, company):
        """The box limit in the company's ShipTime weight unit."""
        try:
            limit_lb = float(
                self.env["ir.config_parameter"].sudo().get_param(MAX_PACKAGE_PARAM) or DEFAULT_MAX_PACKAGE_LB
            )
        except ValueError:
            limit_lb = DEFAULT_MAX_PACKAGE_LB
        unit = company.mh_shipengine_weight_unit or "pound"
        grams_per_unit = _GRAMS_PER_UNIT.get(unit, _GRAMS_PER_UNIT["pound"])
        return limit_lb * _GRAMS_PER_UNIT["pound"] / grams_per_unit

    def _mh_cart_pieces(self, order, cap):
        """Unsplittable pieces of the cart, as weights in the company unit."""
        pieces = []
        for line in order.order_line:
            if line.display_type:
                continue
            if order.mh_shipengine_shipping_line_id and line == order.mh_shipengine_shipping_line_id:
                continue
            if not line.product_id or line.product_id.type == "service":
                continue
            line_weight = (line.product_id.weight or 0.0) * line.product_qty
            if line_weight <= 0:
                continue
            units = line.product_uom_qty
            whole = units >= 1 and abs(units - round(units)) < 1e-6
            if not whole or line_weight <= cap:
                pieces.append(line_weight)
                continue
            units = int(round(units))
            per_unit = line_weight / units
            per_box = max(int(math.floor(cap / per_unit)), 1)
            while units > 0:
                take = min(per_box, units)
                pieces.append(per_unit * take)
                units -= take
        return pieces

    def _mh_shipengine_packages_for_order(self, order, company):
        packages = super()._mh_shipengine_packages_for_order(order, company)
        if order.mh_shipengine_package_ids or len(packages) != 1:
            return packages
        cap = self._mh_max_package_weight(company)
        total = float(packages[0]["weight"]["value"] or 0.0)
        if cap <= 0 or total <= cap:
            return packages

        boxes = []
        for piece in sorted(self._mh_cart_pieces(order, cap), reverse=True):
            for i, load in enumerate(boxes):
                if load + piece <= cap + 1e-9:
                    boxes[i] = load + piece
                    break
            else:
                boxes.append(piece)
        if len(boxes) < 2 or len(boxes) > MAX_BOXES:
            return packages

        _logger.info(
            "%s: cart of %.2f %s rated as %d boxes (limit %.2f): %s",
            order.name, total, company.mh_shipengine_weight_unit, len(boxes), cap,
            ", ".join("%.2f" % b for b in boxes),
        )
        template = packages[0]
        return [
            dict(template, weight=dict(template["weight"], value=round(box, 3)),
                 dimensions=dict(template["dimensions"]))
            for box in boxes
        ]
