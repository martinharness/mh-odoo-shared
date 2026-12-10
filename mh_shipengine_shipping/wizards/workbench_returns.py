"""MH Shipping screen: list the order's return receipts with its deliveries.

A return made with Return on a delivery (e.g. WH/IN/00001, "Return of
WH/OUT/00001") is linked to the sales order, and MH Shipping already opens
from it, but the Deliveries list only showed outgoing transfers. Returns are
now listed too, marked "(return)", so a return label can be picked from the
order's MH Shipping screen (tick Inbound to swap from / to).
"""

from odoo import _, models


class MhShipEngineWizardReturns(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _mh_order_deliveries(self):
        deliveries = super()._mh_order_deliveries()
        order = self.sale_order_id
        if not order:
            return deliveries
        returns = order.picking_ids.filtered(
            lambda p: p.state != "cancel"
            and p.picking_type_id.code == "incoming"
            and p.return_id
        )
        return (deliveries | returns).sorted("id")

    def _mh_refresh_deliveries(self):
        result = super()._mh_refresh_deliveries()
        for line in self.delivery_line_ids:
            if line.picking_id.picking_type_code == "incoming":
                line.state_label = _("%s (return)") % (line.state_label or "")
        return result
