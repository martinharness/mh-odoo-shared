"""Rate shop side of direct Purolator labels.

* A direct Purolator rate (rate_id 'puro-direct:<ServiceID>') carries its
  Purolator ServiceID to the label call in the context, so the company buys
  the label from Purolator rather than ShipTime.
* Print Collect Label: on a direct Purolator rate, when the customer has a
  Purolator account on their Courier Accounts tab, the label is billed to
  that account (PaymentType Receiver) and nothing is charged to the order.
"""

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.purolator_direct import DIRECT_RATE_PREFIX, PURO_BILL_TO_CTX, PURO_SERVICE_CTX


class ResCompanyPurolatorLabels(models.Model):
    """Label hooks live here, not in models/purolator_direct.py: the wizards
    package loads after models, and wizards/shiptime_quote_ship.py replaces
    _mh_shiptime_create_shipment without calling super. This file is the last
    import in wizards/__init__.py, so it wraps that one."""

    _inherit = "res.company"

    def _mh_shiptime_check_labels_allowed(self):
        # A direct Purolator label on the Test environment is free, so the
        # 'Rates only - block label purchase' switch does not stop it.
        if (
            self.env.context.get(PURO_SERVICE_CTX)
            and self._mh_puro_direct_active()
            and self.sudo().mh_puro_environment == "test"
        ):
            return
        return super()._mh_shiptime_check_labels_allowed()

    def _mh_shiptime_create_shipment(self, rate_request, carrier_id, service_id, ref1="", ref2=""):
        if self._mh_puro_is_purolator_label(carrier_id, service_id):
            return self._mh_puro_route_create_shipment(rate_request, ref1=ref1, ref2=ref2)
        return super()._mh_shiptime_create_shipment(rate_request, carrier_id, service_id, ref1=ref1, ref2=ref2)

    def _mh_shiptime_label_pdf(self, ship_id):
        if str(ship_id or "").startswith("PURO-"):
            return self._mh_puro_label_pdf(str(ship_id)[5:])
        return super()._mh_shiptime_label_pdf(ship_id)


class StockPickingPurolatorDirect(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_void_label(self):
        """A direct Purolator label ('PURO-<PIN>') is voided with Purolator
        first; the normal void then clears it from the delivery."""
        for picking in self:
            ship_id = str(picking.mh_shipengine_shipment_id or picking.mh_shipengine_label_id or "")
            if ship_id.startswith("PURO-"):
                picking.company_id._mh_puro_void_shipment(ship_id[5:])
                picking.message_post(body=_("Purolator shipment %s voided with Purolator.") % ship_id[5:])
        return super().action_mh_shipengine_void_label()


def _purolator_account(partner):
    """The customer's own Purolator account number, or ''."""
    if not partner:
        return ""
    commercial = partner.commercial_partner_id
    accounts = partner.env["mh.shipengine.courier.account"].sudo().search([
        ("partner_id", "in", (partner | commercial).ids),
    ])
    for account in accounts:
        if "purolator" in (account.carrier or "").lower() and (account.account_number or "").strip():
            return account.account_number.strip()
    return ""


class MhShipEngineWizardPurolator(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    def _print_label_from_rate(self, rate, apply_to_order=False):
        rate_id = rate.rate_id or ""
        if rate_id.startswith(DIRECT_RATE_PREFIX):
            ctx = {PURO_SERVICE_CTX: rate_id[len(DIRECT_RATE_PREFIX):]}
            return super(MhShipEngineWizardPurolator, self.with_context(**ctx))._print_label_from_rate(
                rate.with_context(**ctx), apply_to_order=apply_to_order)
        return super()._print_label_from_rate(rate, apply_to_order=apply_to_order)


class MhShipEngineWizardRatePurolator(models.TransientModel):
    _inherit = "mh.shipengine.wizard.rate"

    mh_collect_account = fields.Char(compute="_compute_mh_collect", string="Collect Account")
    mh_can_print_collect = fields.Boolean(compute="_compute_mh_collect")

    @api.depends("rate_id", "wizard_id.sale_order_id", "can_print_label")
    def _compute_mh_collect(self):
        for rate in self:
            account = ""
            if (rate.rate_id or "").startswith(DIRECT_RATE_PREFIX) and not rate.wizard_id.swap_address:
                account = _purolator_account(rate.wizard_id.sale_order_id.partner_shipping_id
                                             or rate.wizard_id.sale_order_id.partner_id)
            rate.mh_collect_account = account
            rate.mh_can_print_collect = bool(account and rate.can_print_label)

    def action_print_collect_label(self):
        """Label billed to the customer's own Purolator account. The order's
        shipping charge is left alone - the customer pays Purolator."""
        self.ensure_one()
        account = self.mh_collect_account
        if not account:
            raise UserError(_("This customer has no Purolator account on their Courier Accounts tab."))
        ctx = {PURO_BILL_TO_CTX: {"type": "Receiver", "account": account}}
        wizard = self.wizard_id.with_context(**ctx)
        return wizard._print_label_from_rate(self.with_context(**ctx), apply_to_order=False)
