"""Rate shop / label side of DHL Express (models/dhl_direct.py)."""

from odoo import _, models

from ..models.dhl_direct import DHL_CARRIER_ID, DHL_DIRECT_RATE_PREFIX, DHL_SERVICE_CTX


class ResCompanyDhlLabels(models.Model):
    _inherit = "res.company"

    def _mh_shiptime_create_shipment(self, rate_request, carrier_id, service_id, ref1="", ref2=""):
        if str(carrier_id or "") == DHL_CARRIER_ID:
            return self.with_context(**{DHL_SERVICE_CTX: self.env.context.get(DHL_SERVICE_CTX) or service_id}) \
                ._mh_dhl_route_create_shipment(rate_request, ref1=ref1, ref2=ref2)
        return super()._mh_shiptime_create_shipment(rate_request, carrier_id, service_id, ref1=ref1, ref2=ref2)

    def _mh_shiptime_label_pdf(self, ship_id):
        if str(ship_id or "").startswith("DHL-"):
            return self._mh_dhl_label_pdf(str(ship_id)[4:])
        return super()._mh_shiptime_label_pdf(ship_id)


class StockPickingDhlDirect(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_void_label(self):
        """A DHL Express label ('DHL-<waybill>') is marked voided on its
        shipment record; the normal void then clears it from the delivery."""
        for picking in self:
            ship_id = str(picking.mh_shipengine_shipment_id or picking.mh_shipengine_label_id or "")
            if ship_id.startswith("DHL-"):
                note = picking.company_id._mh_dhl_void(ship_id[4:])
                picking.message_post(body=_("DHL Express: %s.") % note)
        return super().action_mh_shipengine_void_label()


class MhShipEngineWizardDhl(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _print_label_from_rate(self, rate, apply_to_order=False):
        rate_id = rate.rate_id or ""
        if rate_id.startswith(DHL_DIRECT_RATE_PREFIX):
            ctx = {DHL_SERVICE_CTX: rate_id[len(DHL_DIRECT_RATE_PREFIX):]}
            return super(MhShipEngineWizardDhl, self.with_context(**ctx))._print_label_from_rate(
                rate.with_context(**ctx), apply_to_order=apply_to_order)
        return super()._print_label_from_rate(rate, apply_to_order=apply_to_order)
