from odoo import models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _mh_shipengine_shipping_line_name(self, rate_payload=None):
        self.ensure_one()

        payload = dict(rate_payload or {})
        carrier = self.carrier_id

        # A non-ShipTime delivery method (e.g. We Determine and Charge the
        # Bestway, Include package from Harness Hardware) names the line - but
        # not once a ShipTime rate has been applied over it: then the line shows
        # the courier service that was chosen. Without this, applying a rate
        # renamed the line and the clean-up right after renamed it back.
        if (
            not payload
            and carrier
            and carrier.delivery_type != "mh_shipengine"
            and not self._mh_shipengine_rate_applied_over_carrier()
        ):
            service_name = (carrier.name or "").strip()
            if not service_name or service_name.lower() == "shipping":
                return "Shipping"
            return "Shipping - %s" % service_name

        return super()._mh_shipengine_shipping_line_name(rate_payload=rate_payload)
