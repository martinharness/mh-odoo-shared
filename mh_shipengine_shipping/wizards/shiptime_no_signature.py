"""No-signature delivery, per customer and per shipment.

Bev Sommer (Sommer Ranch Stockdog Supply) asked on 2026-10-16 that Purolator
stop asking for a signature: two of her shipments were held up by it.

The option rides on the shipment request as ``serviceOptions`` =
``NO_SIGNATURE_REQUIRED``; the label is bought from the same request, so it
carries through. Purolator and Loomis labels honour it; Canada Post and UPS
ask for no signature unless told to.

  * res.partner: "No Signature Required" - set on the customer (the company
    contact or the delivery address; either one counts).
  * MH Shipping screen: the same checkbox, filled from the customer when the
    wizard opens and changeable for a single shipment.
"""

from odoo import api, fields, models

NO_SIGNATURE_OPTION = "NO_SIGNATURE_REQUIRED"


class ResPartner(models.Model):
    _inherit = "res.partner"

    mh_shiptime_no_signature = fields.Boolean(
        string="No Signature Required",
        help="Ship to this customer without asking the courier for a signature "
        "on delivery. Applies to labels made from MH Shipping; it can still be "
        "changed per shipment there.",
    )


class MhShipEngineWizard(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    mh_shiptime_no_signature = fields.Boolean(
        string="No Signature Required",
        compute="_compute_mh_shiptime_no_signature",
        store=True,
        readonly=False,
        help="Ask the courier not to require a signature on delivery. Filled "
        "from the customer's setting; change it here for this shipment only. "
        "Get Rates again after changing it.",
    )

    @api.depends("sale_order_id")
    def _compute_mh_shiptime_no_signature(self):
        for wizard in self:
            order = wizard.sale_order_id
            partners = order.partner_shipping_id | order.partner_id
            partners |= partners.mapped("commercial_partner_id")
            wizard.mh_shiptime_no_signature = any(partners.mapped("mh_shiptime_no_signature"))

    def _build_rate_request(self):
        request = super()._build_rate_request()
        if self.mh_shiptime_no_signature and not self.swap_address:
            options = list(request.get("serviceOptions") or [])
            if NO_SIGNATURE_OPTION not in options:
                options.append(NO_SIGNATURE_OPTION)
            request["serviceOptions"] = options
        return request
