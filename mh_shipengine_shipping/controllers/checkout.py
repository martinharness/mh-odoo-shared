import json

from odoo import http
from odoo.http import request


class MHShipEngineCheckoutController(http.Controller):

    @http.route(
        "/mh_shipengine/quote_later_carriers",
        type="http",
        auth="public",
        website=True,
        methods=["GET"],
    )
    def quote_later_carriers(self, **kwargs):
        """Checkout delivery-method hints for checkout_delivery_sort.js.

        * "<carrier id>": the label shown instead of "Free" for the
          quote-later and customer-pays (Freight Collect / prepaid label)
          methods.
        * "_bottom": the methods that are not a courier rate (those plus
          Pick up in store), in sequence order; they are listed under the
          rates.
        * "_default": the method selected when no courier rate came back
          (the first quote-later one, "We Determine and Charge the Bestway").
        """
        Carrier = request.env["delivery.carrier"].sudo()
        labelled = Carrier.search([
            "|",
            ("mh_quote_shipping_later", "=", True),
            ("mh_collect_mode", "!=", False),
        ])
        payload = {}
        for carrier in labelled:
            default = "To be confirmed" if carrier.mh_quote_shipping_later else "Your account"
            payload[str(carrier.id)] = carrier.mh_quote_shipping_later_label or default
        bottom = (labelled | Carrier.search([("delivery_type", "=", "in_store")])).sorted(
            lambda c: (c.sequence, c.id))
        payload["_bottom"] = [str(c.id) for c in bottom]
        fallback = labelled.filtered("mh_quote_shipping_later").sorted(lambda c: (c.sequence, c.id))[:1]
        payload["_default"] = str(fallback.id) if fallback else ""
        return request.make_response(
            json.dumps(payload),
            headers=[("Content-Type", "application/json")],
        )
