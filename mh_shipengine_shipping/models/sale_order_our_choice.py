"""Orders where the customer left the shipping service up to us.

"We Determine and Charge the Bestway" and "Include package from Harness
Hardware" are delivery methods ticked "We Choose the Service"
(mh_skip_service_change_warning). The ShipTime wizard used to recognise them
only by the text of the shipping line, so it had to leave that text alone:
after a ShipTime rate was applied, the line went straight back to the delivery
method's name instead of the courier service. Applying a rate does not change
order.carrier_id unless the ShipTime service is linked to a website delivery
method, and most are not, so the order still pointed at Bestway / HH.

The order now remembers the customer's choice in mh_shipping_our_choice, set
whenever the order's delivery method is chosen (website checkout, Add
Shipping, or by hand) and left alone while a ShipTime rate is applied. The
wizard skips the service-change popup on that flag, so the shipping line is
free to show the courier service that was actually used.
"""

from odoo import api, fields, models

_APPLYING_RATE_CTX = "mh_shiptime_applying_rate"


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mh_shipping_our_choice = fields.Boolean(
        string="Customer Left Shipping to Us",
        copy=False,
        help="The delivery method the customer chose is one where we pick the "
        "service (e.g. We Determine and Charge the Bestway, Include package "
        "from Harness Hardware). Kept after a ShipTime rate is applied, so "
        "re-rating the order does not ask to confirm a service change.",
    )

    @api.model
    def _mh_shipping_our_choice_from_carrier(self, carrier_id):
        if not carrier_id:
            return False
        carrier = self.env["delivery.carrier"].sudo().browse(carrier_id).exists()
        return bool(carrier and carrier.mh_skip_service_change_warning)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("carrier_id") and "mh_shipping_our_choice" not in vals:
                vals["mh_shipping_our_choice"] = self._mh_shipping_our_choice_from_carrier(
                    vals["carrier_id"]
                )
        return super().create(vals_list)

    def write(self, vals):
        if (
            "carrier_id" in vals
            and "mh_shipping_our_choice" not in vals
            and not self.env.context.get(_APPLYING_RATE_CTX)
        ):
            vals = dict(
                vals,
                mh_shipping_our_choice=self._mh_shipping_our_choice_from_carrier(
                    vals.get("carrier_id")
                ),
            )
        return super().write(vals)

    def _mh_shipengine_apply_rate_to_order(self, rate_payload):
        # Applying a rate may point carrier_id at the ShipTime delivery method;
        # that is our pick, not the customer's, so keep the flag as it is.
        line = super(
            SaleOrder, self.with_context(**{_APPLYING_RATE_CTX: True})
        )._mh_shipengine_apply_rate_to_order(rate_payload)
        # Name the line from the order as it now stands (rate saved, line
        # linked). The clean-up inside the apply ran before the rate was
        # recognised as applied, and put the delivery method's name back.
        self.invalidate_recordset()
        self._mh_shipengine_clean_existing_shipping_line_names()
        return line

    def _mh_shipengine_rate_applied_over_carrier(self):
        """True once a ShipTime rate has been applied to this order's current
        shipping line (the line is still on the order)."""
        self.ensure_one()
        line = self.mh_shipengine_shipping_line_id
        return bool(
            self.mh_shipengine_selected_rated_at
            and (self.mh_shipengine_selected_service_name or self.mh_shipengine_selected_service_code)
            and line
            and line in self.order_line
        )
