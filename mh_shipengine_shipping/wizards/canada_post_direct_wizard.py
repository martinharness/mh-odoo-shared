"""Rate shop / label side of direct Canada Post.

Loaded last in wizards/__init__.py so these res.company hooks wrap
wizards/shiptime_quote_ship.py (which replaces the ShipTime label purchase
without calling super) and the Purolator hooks.
"""

from odoo import _, models

from ..models.canada_post_direct import CP_DIRECT_RATE_PREFIX, CP_SERVICE_CTX


class ResCompanyCanadaPostLabels(models.Model):
    _inherit = "res.company"

    def _mh_shiptime_check_labels_allowed(self):
        # A development-environment Canada Post label is free.
        if (
            self.env.context.get(CP_SERVICE_CTX)
            and self._mh_cp_direct_active()
            and self.sudo().mh_cp_environment == "test"
        ):
            return
        return super()._mh_shiptime_check_labels_allowed()

    def _mh_shiptime_create_shipment(self, rate_request, carrier_id, service_id, ref1="", ref2=""):
        if self._mh_cp_is_cp_label(carrier_id, service_id):
            return self._mh_cp_route_create_shipment(rate_request, ref1=ref1, ref2=ref2)
        return super()._mh_shiptime_create_shipment(rate_request, carrier_id, service_id, ref1=ref1, ref2=ref2)

    def _mh_shiptime_label_pdf(self, ship_id):
        if str(ship_id or "").startswith("CP-"):
            return self._mh_cp_label_pdf(str(ship_id)[3:])
        return super()._mh_shiptime_label_pdf(ship_id)


class StockPickingCanadaPostDirect(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_void_label(self):
        """A direct Canada Post label ('CP-<ids>') is voided (or refunded, once
        manifested) with Canada Post first; the normal void then clears it."""
        for picking in self:
            ship_id = str(picking.mh_shipengine_shipment_id or picking.mh_shipengine_label_id or "")
            if ship_id.startswith("CP-"):
                note = picking.company_id._mh_cp_void(ship_id[3:])
                picking.message_post(body=_("Canada Post: %s.") % note)
        return super().action_mh_shipengine_void_label()


class MhShipEngineWizardCanadaPost(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _print_label_from_rate(self, rate, apply_to_order=False):
        rate_id = rate.rate_id or ""
        if rate_id.startswith(CP_DIRECT_RATE_PREFIX):
            ctx = {CP_SERVICE_CTX: rate_id[len(CP_DIRECT_RATE_PREFIX):]}
            return super(MhShipEngineWizardCanadaPost, self.with_context(**ctx))._print_label_from_rate(
                rate.with_context(**ctx), apply_to_order=apply_to_order)
        return super()._print_label_from_rate(rate, apply_to_order=apply_to_order)
