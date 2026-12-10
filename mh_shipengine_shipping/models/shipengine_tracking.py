from odoo import _, fields, models
from odoo.exceptions import UserError


class MhShipengineTracking(models.Model):
    """One tracking number per row.

    A shipment usually has one tracking number, but some carriers (Canada Post
    especially) return several - one per parcel - for a single label. The old
    single ``mh_shipengine_tracking_number`` char on the picking kept only the
    first. This model holds every tracking number, each row denormalising the
    shipment details the ShipEngine tab / report needs so the list reads cleanly
    without joining back to the picking for each column.
    """

    _name = "mh.shipengine.tracking"
    _description = "ShipEngine Tracking Number"
    _order = "picking_id, sequence, id"

    picking_id = fields.Many2one(
        "stock.picking",
        string="Delivery",
        required=True,
        ondelete="cascade",
        index=True,
    )
    company_id = fields.Many2one(related="picking_id.company_id", store=True)
    currency_id = fields.Many2one(related="picking_id.mh_shipengine_currency_id")
    sequence = fields.Integer(default=10)

    tracking_number = fields.Char(string="Tracking Number")
    tracking_url = fields.Char(string="Tracking URL")
    carrier_code = fields.Char(string="Carrier")
    service_name = fields.Char(string="Service Type")
    date_created = fields.Datetime(string="Date Created")
    estimated_delivery_date = fields.Char(string="ETA")
    total_cost = fields.Monetary(string="Total Cost", currency_field="currency_id")
    dimensions_display = fields.Char(string="Dimensions")
    weight_display = fields.Char(string="Weight")
    label_url = fields.Char(string="Label URL")
    label_attachment_id = fields.Many2one("ir.attachment", string="Label PDF")

    # Shipment-level figures/state, surfaced on the row so the delivery's
    # ShipEngine tab needs no separate "Shipment" header block. These are
    # per-label (per picking), so every row of one label shows the same values.
    quoted_rate = fields.Monetary(
        string="Quoted Rate",
        related="picking_id.mh_shipengine_quoted_rate",
        currency_field="currency_id",
    )
    handling_charge = fields.Monetary(
        string="Handling",
        related="picking_id.mh_shipengine_handling_charge",
        currency_field="currency_id",
    )
    charge_applied = fields.Boolean(
        string="Charge Applied",
        related="picking_id.mh_shipengine_charge_applied",
    )

    def action_track(self):
        self.ensure_one()
        url = self.tracking_url or self.picking_id.mh_shipengine_tracking_url
        if not url:
            raise UserError(_("No tracking URL is saved for this tracking number."))
        return {"type": "ir.actions.act_url", "url": url, "target": "new"}

    def action_download_label(self):
        self.ensure_one()
        attachment = self.label_attachment_id or self.picking_id.mh_shipengine_label_attachment_id
        if attachment:
            return {
                "type": "ir.actions.act_url",
                "url": "/web/content/%s?download=true" % attachment.id,
                "target": "self",
            }
        url = self.label_url or self.picking_id.mh_shipengine_label_url
        if url:
            return {"type": "ir.actions.act_url", "url": url, "target": "new"}
        raise UserError(_("No label is available to download for this shipment."))

    def action_apply_charge(self):
        """Row shortcut: apply this label's shipping charge to the sales order.

        Delegates to the delivery so the "Apply Shipping Charge" action lives on
        the tracking row (a mis-click on Print need not be voided to fix)."""
        self.ensure_one()
        if not self.picking_id:
            raise UserError(_("This tracking number is not linked to a delivery."))
        return self.picking_id.action_mh_shipengine_apply_charge_to_order()

    def action_void_label(self):
        """Row shortcut: void this label from the tracking row.

        A label may carry several tracking numbers (one per parcel); voiding it
        removes the whole label and all its tracking rows."""
        self.ensure_one()
        if not self.picking_id:
            raise UserError(_("This tracking number is not linked to a delivery."))
        return self.picking_id.action_mh_shipengine_void_label()
