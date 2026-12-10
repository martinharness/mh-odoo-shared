"""Rate shop / label side of direct UPS.

Loaded last in wizards/__init__.py so these res.company hooks wrap
wizards/shiptime_quote_ship.py (which replaces the ShipTime label purchase
without calling super) and the Purolator, Canada Post and Loomis hooks.

Print Collect Label (added for Purolator) also works on a direct UPS rate
when the customer has a UPS account on their Courier Accounts tab: the
label is billed to it (UPS Bill Receiver) and nothing goes on the order.
"""

from odoo import _, api, models
from odoo.exceptions import UserError

from ..models.ups_direct import UPS_BILL_TO_CTX, UPS_DIRECT_RATE_PREFIX, UPS_SERVICE_CTX


class ResCompanyUpsLabels(models.Model):
    _inherit = "res.company"

    def _mh_shiptime_check_labels_allowed(self):
        # A UPS Test (CIE) label is free.
        if (
            self.env.context.get(UPS_SERVICE_CTX)
            and self._mh_ups_direct_active()
            and self.sudo().mh_ups_environment == "test"
        ):
            return
        return super()._mh_shiptime_check_labels_allowed()

    def _mh_shiptime_create_shipment(self, rate_request, carrier_id, service_id, ref1="", ref2=""):
        if self._mh_ups_is_ups_label(carrier_id, service_id):
            return self._mh_ups_route_create_shipment(rate_request, ref1=ref1, ref2=ref2)
        return super()._mh_shiptime_create_shipment(rate_request, carrier_id, service_id, ref1=ref1, ref2=ref2)

    def _mh_shiptime_label_pdf(self, ship_id):
        if str(ship_id or "").startswith("UPS-"):
            return self._mh_ups_label_pdf(str(ship_id)[4:])
        return super()._mh_shiptime_label_pdf(ship_id)


class StockPickingUpsDirect(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_void_label(self):
        """A direct UPS label ('UPS-<shipment #>') is voided with UPS
        first; the normal void then clears it."""
        for picking in self:
            ship_id = str(picking.mh_shipengine_shipment_id or picking.mh_shipengine_label_id or "")
            if ship_id.startswith("UPS-"):
                note = picking.company_id._mh_ups_void(ship_id[4:])
                picking.message_post(body=_("UPS: %s.") % note)
        return super().action_mh_shipengine_void_label()


def _ups_account(partner):
    """The customer's own UPS account number, or ''."""
    if not partner:
        return ""
    commercial = partner.commercial_partner_id
    accounts = partner.env["mh.shipengine.courier.account"].sudo().search([
        ("partner_id", "in", (partner | commercial).ids),
    ])
    for account in accounts:
        if "ups" in (account.carrier or "").lower() and (account.account_number or "").strip():
            return account.account_number.strip().upper()
    return ""


class MhShipEngineWizardUps(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _print_label_from_rate(self, rate, apply_to_order=False):
        rate_id = rate.rate_id or ""
        if rate_id.startswith(UPS_DIRECT_RATE_PREFIX):
            ctx = {UPS_SERVICE_CTX: rate_id[len(UPS_DIRECT_RATE_PREFIX):]}
            return super(MhShipEngineWizardUps, self.with_context(**ctx))._print_label_from_rate(
                rate.with_context(**ctx), apply_to_order=apply_to_order)
        return super()._print_label_from_rate(rate, apply_to_order=apply_to_order)


class MhShipEngineWizardRateUps(models.TransientModel):
    _inherit = "mh.shipengine.wizard.rate"

    @api.depends("rate_id", "wizard_id.sale_order_id", "can_print_label")
    def _compute_mh_collect(self):
        super()._compute_mh_collect()
        for rate in self:
            if (rate.rate_id or "").startswith(UPS_DIRECT_RATE_PREFIX) and not rate.wizard_id.swap_address:
                order = rate.wizard_id.sale_order_id
                account = _ups_account(order.partner_shipping_id or order.partner_id)
                rate.mh_collect_account = account
                rate.mh_can_print_collect = bool(account and rate.can_print_label)

    def action_print_collect_label(self):
        if not (self.rate_id or "").startswith(UPS_DIRECT_RATE_PREFIX):
            return super().action_print_collect_label()
        self.ensure_one()
        account = self.mh_collect_account
        if not account:
            raise UserError(_("This customer has no UPS account on their Courier Accounts tab."))
        ctx = {UPS_BILL_TO_CTX: account}
        wizard = self.wizard_id.with_context(**ctx)
        return wizard._print_label_from_rate(self.with_context(**ctx), apply_to_order=False)
