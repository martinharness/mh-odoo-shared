from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mh_shipengine_tracking_ids = fields.Many2many(
        "mh.shipengine.tracking",
        string="ShipEngine Tracking",
        compute="_compute_mh_shipengine_tracking_ids",
        help="Every ShipEngine tracking number across this order's outgoing deliveries.",
    )

    @api.depends("picking_ids.mh_shipengine_tracking_ids")
    def _compute_mh_shipengine_tracking_ids(self):
        for order in self:
            pickings = order.picking_ids.filtered(
                lambda picking: picking.picking_type_id.code == "outgoing"
                and picking.state != "cancel"
            )
            order.mh_shipengine_tracking_ids = pickings.mh_shipengine_tracking_ids
