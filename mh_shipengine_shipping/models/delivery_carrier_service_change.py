from odoo import fields, models


class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    mh_skip_service_change_warning = fields.Boolean(
        string="We Choose the Service",
        help=(
            "The customer left the choice of shipping service to us (for example "
            "'We Determine and Charge the Bestway'). When the order's current "
            "shipping line is this delivery method, the ShipEngine wizard does not "
            "show the 'Confirm Shipping Service Change' popup when a rate is "
            "applied or a label is printed."
        ),
    )
