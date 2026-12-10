from odoo import models


class StockPickingShipEngineShipper(models.Model):
    _inherit = "stock.picking"

    def send_to_shipper(self):
        """Skip Odoo's validation-time shipper call for ShipEngine carriers.

        ShipEngine labels are created explicitly from our own wizard
        (``action_mh_shipengine_open``), not when the delivery is validated.

        Core ``stock_delivery.stock.picking.send_to_shipper`` runs
        ``self.carrier_id.send_shipping(self)[0]`` unconditionally, and our
        ``mh_shipengine`` implementation of ``send_shipping`` returns an empty
        list, which raised ``IndexError: list index out of range`` and rolled
        back the entire validation.

        Skipping the call is the right behaviour here: letting core proceed
        would also overwrite ``carrier_price``, post a misleading "Shipment
        sent to carrier" note in the chatter, and push a delivery cost line
        onto the sales order.
        """
        self.ensure_one()
        if self.carrier_id.delivery_type == "mh_shipengine":
            return False
        return super().send_to_shipper()
