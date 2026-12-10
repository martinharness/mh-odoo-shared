from odoo import fields, models


class MhShipEnginePackage(models.Model):
    _name = "mh.shipengine.package"
    _description = "Martin Harness ShipEngine Package"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    sale_order_id = fields.Many2one(
        "sale.order",
        string="Sales Order",
        ondelete="cascade",
        index=True,
    )
    name = fields.Char(string="Package", default="Package")
    length = fields.Float(required=True)
    width = fields.Float(required=True)
    height = fields.Float(required=True)
    weight = fields.Float(required=True)
    # True once a user has typed an actual weight/dimensions for this package.
    # Manual packages are restored verbatim on the next ShipEngine open; packages
    # still holding the auto-estimate are re-estimated so they stay live as the
    # order changes.
    mh_manual = fields.Boolean(string="Manually Entered", default=False)
