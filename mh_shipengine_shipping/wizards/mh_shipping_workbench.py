"""MH Shipping: one screen for rating, labels and charges.

The old flow had a ShipTime button (the rate window), a Shipping tab on the
sales order and a ShipTime tab on the delivery, and labels could only be made
from the delivery. This file turns the rate window into the single MH Shipping
screen:

* Opened from the sales order or a delivery, it lists every delivery of the
  order with its label, tracking and whether its shipping charge is on the
  order / invoiced. Clicking a delivery switches the screen to it, so a
  backorder can be rated and labelled from the order too; its charge lands on
  its own shipping line (amh_shipengine_per_shipment.py) and is invoiced with
  that shipment.
* From the sales order it starts on the first delivery that still needs a
  label.
* The package estimate follows the selected delivery's own products when the
  order is split, and the first shipment adds the Harness Hardware package
  weight entered on the SFH board (amh.sfh.entry.weight, kg).
* It shows what the customer chose at checkout and warns when the order's
  saved shipping choice disagrees with it.
"""

import re

from odoo import _, api, fields, models

_SFH_NUMBER = re.compile(r"(\d*[.,]?\d+)")


class MhShipEngineWizardDelivery(models.TransientModel):
    _name = "mh.shipengine.wizard.delivery"
    _description = "MH Shipping - delivery of the order"
    _order = "sequence, id"

    wizard_id = fields.Many2one("mh.shipengine.wizard", required=True, ondelete="cascade")
    sequence = fields.Integer()
    picking_id = fields.Many2one("stock.picking", string="Transfer", readonly=True)
    name = fields.Char(string="Delivery", readonly=True)
    state_label = fields.Char(string="Status", readonly=True)
    is_current = fields.Boolean(readonly=True)
    has_label = fields.Boolean(readonly=True)
    label_service = fields.Char(string="Label", readonly=True)
    tracking = fields.Char(string="Tracking", readonly=True)
    currency_id = fields.Many2one(related="wizard_id.currency_id", readonly=True)
    charge = fields.Monetary(string="Charge", readonly=True)
    charge_status = fields.Char(string="Billing", readonly=True)
    can_apply_charge = fields.Boolean(readonly=True)

    def action_select(self):
        self.ensure_one()
        wizard, picking = self.wizard_id, self.picking_id
        return wizard._mh_select_picking(picking)

    def action_download_label(self):
        self.ensure_one()
        return self.picking_id.action_mh_shipengine_download_label()

    def action_apply_charge(self):
        self.ensure_one()
        wizard, picking = self.wizard_id, self.picking_id
        picking.action_mh_shipengine_apply_charge_to_order()
        wizard._mh_refresh_deliveries()  # replaces this row
        return wizard._reopen()

    def action_track(self):
        self.ensure_one()
        return self.picking_id.action_mh_shipengine_open_tracking()

    def action_open_delivery(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "stock.picking",
            "res_id": self.picking_id.id,
            "view_mode": "form",
            "target": "current",
        }


class MhShipEngineWizardWorkbench(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    delivery_line_ids = fields.One2many("mh.shipengine.wizard.delivery", "wizard_id", string="Deliveries")
    mh_order_name = fields.Char(related="sale_order_id.name", string="Order")
    mh_partner_id = fields.Many2one(related="sale_order_id.partner_id", string="Customer")
    mh_ship_to = fields.Char(compute="_compute_mh_choice", string="Ship To")
    mh_customer_choice = fields.Char(compute="_compute_mh_choice", string="Customer Chose")
    mh_choice_warning = fields.Char(compute="_compute_mh_choice")
    mh_sfh_weight_note = fields.Char(compute="_compute_mh_choice")

    def _compute_display_name(self):
        for wizard in self:
            wizard.display_name = _("MH Shipping")

    def default_get(self, fields_list):
        # Handling always starts at the standard $2, whatever an earlier
        # session or the website checkout saved on the order.
        res = super().default_get(fields_list)
        if "handling_charge" in fields_list or "handling_charge" in res:
            res["handling_charge"] = self.MH_DEFAULT_HANDLING_CHARGE
        return res

    # ------------------------------------------------------------------
    # header facts
    # ------------------------------------------------------------------
    @api.depends("sale_order_id", "picking_id")
    def _compute_mh_choice(self):
        for wizard in self:
            order = wizard.sale_order_id
            ship_to = order.partner_shipping_id if order else False
            wizard.mh_ship_to = ", ".join(p for p in (
                ship_to.city if ship_to else "",
                ship_to.state_id.code if ship_to and ship_to.state_id else "",
                ship_to.zip if ship_to else "",
                ship_to.country_id.code if ship_to and ship_to.country_id else "",
            ) if p) if ship_to else ""
            carrier = order.carrier_id if order else False
            wizard.mh_customer_choice = carrier.name if carrier else ""
            warning = ""
            if carrier and carrier.delivery_type == "mh_shipengine" and carrier.mh_shipengine_service_id:
                service = carrier.mh_shipengine_service_id
                saved = (order.mh_shipengine_selected_service_code or "").strip()
                if saved and service.service_code and saved != service.service_code:
                    warning = _(
                        "The customer chose %(chosen)s at checkout, but the order's saved shipping "
                        "choice says %(saved)s. Ship %(chosen)s unless you have agreed otherwise."
                    ) % {"chosen": carrier.name, "saved": order.mh_shipengine_selected_service_name or saved}
            wizard.mh_choice_warning = warning
            sfh = wizard._mh_sfh_weight_kg() if wizard._mh_is_first_shipment() else 0.0
            wizard.mh_sfh_weight_note = (
                _("Includes %s kg from the SFH board (Harness Hardware package).") % ("%g" % sfh)
            ) if sfh else ""

    # ------------------------------------------------------------------
    # deliveries
    # ------------------------------------------------------------------
    def _mh_order_deliveries(self):
        self.ensure_one()
        order = self.sale_order_id
        if not order:
            return self.env["stock.picking"]
        return order.picking_ids.filtered(
            lambda p: p.state != "cancel"
            and (not p.picking_type_id or p.picking_type_id.code == "outgoing")
        ).sorted("id")

    def _mh_charge_status(self, picking):
        """(status text, can apply) for a delivery's shipping charge."""
        order = self.sale_order_id
        if not picking.mh_shipengine_label_id:
            return "", False
        if not picking.mh_shipengine_charge_applied:
            return _("Not on order"), True
        lines = order.order_line.filtered(
            lambda l: "mh_shipengine_picking_id" in l._fields and l.mh_shipengine_picking_id == picking)
        if not lines:
            lines = order.order_line.filtered(
                lambda l: l.is_delivery and not l.mh_shipengine_picking_id) if "is_delivery" in order.order_line._fields else lines
        if lines and all(l.qty_invoiced for l in lines):
            invoices = lines.invoice_lines.move_id.filtered(lambda m: m.state != "cancel")
            return (_("Invoiced %s") % ", ".join(invoices.mapped("name")) if invoices else _("Invoiced")), False
        return _("On order"), False

    def _mh_refresh_deliveries(self):
        for wizard in self:
            wizard.delivery_line_ids.unlink()
            states = dict(self.env["stock.picking"]._fields["state"]._description_selection(self.env))
            values = []
            for index, picking in enumerate(wizard._mh_order_deliveries()):
                status, can_apply = wizard._mh_charge_status(picking)
                state = states.get(picking.state, picking.state)
                if picking.backorder_id:
                    state = _("%s (backorder)") % state
                values.append({
                    "wizard_id": wizard.id,
                    "sequence": index,
                    "picking_id": picking.id,
                    "name": picking.name,
                    "state_label": state,
                    "is_current": picking == wizard.picking_id,
                    "has_label": bool(picking.mh_shipengine_label_id),
                    "label_service": (picking.mh_shipengine_service_name or "") if picking.mh_shipengine_label_id else "",
                    "tracking": picking.mh_shipengine_tracking_number or "",
                    "charge": picking.mh_shipengine_customer_charge if picking.mh_shipengine_label_id else 0.0,
                    "charge_status": status,
                    "can_apply_charge": can_apply,
                })
            if values:
                self.env["mh.shipengine.wizard.delivery"].create(values)

    @api.model
    def _mh_default_picking_for_order(self, order):
        pickings = order.picking_ids.filtered(
            lambda p: p.state not in ("cancel",)
            and (not p.picking_type_id or p.picking_type_id.code == "outgoing")
        ).sorted("id")
        todo = pickings.filtered(lambda p: p.state not in ("done", "cancel") and not p.mh_shipengine_label_id)
        if todo:
            return todo[:1]
        return order._mh_shipengine_get_delivery_for_label(raise_if_problem=False)

    def _mh_new_auto_package(self):
        """Replace the packages with one auto-estimated box for the delivery."""
        self.ensure_one()
        self.package_line_ids.unlink()
        self.env["mh.shipengine.wizard.package"].create({
            "wizard_id": self.id,
            "sequence": 10,
            "name": "Package 1",
            "length": 5.0,
            "width": 5.0,
            "height": 5.0,
            "weight": self._mh_shipengine_default_package_weight(),
            "mh_manual": False,
        })

    def action_mh_reset_weight(self):
        """Put the estimated weight back on the first package (the delivery's
        products, plus the SFH package on the first shipment)."""
        self.ensure_one()
        if self.has_active_label:
            return False
        packages = self.package_line_ids.sorted("sequence")
        if not packages:
            self._mh_new_auto_package()
        else:
            packages[:1].write({"weight": self._mh_shipengine_default_package_weight(), "mh_manual": False})
        self.rate_line_ids.unlink()
        if "missing_rate_ids" in self._fields:
            self.missing_rate_ids.unlink()
        self.error_message = False
        return False

    def _mh_select_picking(self, picking):
        self.ensure_one()
        if picking and picking != self.picking_id:
            if self.picking_id and self.package_line_ids and not self.has_active_label:
                self._save_packages_to_order()
            self.write({"picking_id": picking.id, "error_message": False})
            self.rate_line_ids.unlink()
            if "missing_rate_ids" in self._fields:
                self.missing_rate_ids.unlink()
            if not picking.mh_shipengine_label_id:
                self._mh_new_auto_package()
        self._mh_refresh_deliveries()
        return self._reopen()

    # ------------------------------------------------------------------
    # weight: per delivery, plus the SFH board's HH package
    # ------------------------------------------------------------------
    def _mh_is_first_shipment(self):
        self.ensure_one()
        picking = self.picking_id
        if not picking:
            return True
        return not picking.backorder_id

    def _mh_sfh_weight_kg(self):
        self.ensure_one()
        order = self.sale_order_id
        if not order or "amh.sfh.entry" not in self.env:
            return 0.0
        Entry = self.env["amh.sfh.entry"].sudo()
        domain = [("sale_order_id", "=", order.id)]
        if "dismissed" in Entry._fields:
            domain.append(("dismissed", "=", False))
        total = 0.0
        for entry in Entry.search(domain):
            match = _SFH_NUMBER.search(str(entry.weight or ""))
            if match:
                total += float(match.group(1).replace(",", "."))
        return round(total, 3)

    def _mh_shipengine_default_package_weight(self):
        weight = super()._mh_shipengine_default_package_weight()
        order = self.sale_order_id
        company = order.company_id if order else False
        if not company:
            return weight
        picking = self.picking_id
        if picking and len(self._mh_order_deliveries()) > 1:
            # Split order: weigh only what this delivery carries.
            raw = 0.0
            for move in picking.move_ids.filtered(lambda m: m.state != "cancel"):
                product = move.product_id
                if not product or product.type == "service":
                    continue
                raw += (product.weight or 0.0) * (move.product_qty or 0.0)
            if raw:
                weight = company._mh_shipengine_weight_to_setting(raw) or weight
        if self._mh_is_first_shipment():
            sfh_kg = self._mh_sfh_weight_kg()
            if sfh_kg:
                grams = company._MH_WEIGHT_UNIT_GRAMS
                unit = company.mh_shipengine_weight_unit or "pound"
                weight = round(weight + sfh_kg * 1000.0 / grams.get(unit, 1000.0), 3)
        return weight

    # ------------------------------------------------------------------
    # navigation
    # ------------------------------------------------------------------
    def _reopen(self):
        action = super()._reopen()
        if isinstance(action, dict):
            action["name"] = _("MH Shipping")
        return action

    def action_back_to_order(self):
        self.ensure_one()
        if self.package_line_ids and not self.has_active_label:
            self._save_packages_to_order()
        return self._mh_shipengine_return_action()

    def action_void_existing_label(self):
        result = super().action_void_existing_label()
        self._mh_refresh_deliveries()
        return result


class SaleOrderMhShipping(models.Model):
    _inherit = "sale.order"

    mh_label_count = fields.Integer(compute="_compute_mh_label_count", string="Labels")

    def _compute_mh_label_count(self):
        for order in self:
            order.mh_label_count = len(order.picking_ids.filtered(lambda p: p.mh_shipengine_label_id))

    def action_mh_shipengine_open(self):
        action = super().action_mh_shipengine_open()
        wizard = self.env["mh.shipengine.wizard"].browse((action or {}).get("res_id")).exists()
        if wizard:
            picking = wizard._mh_default_picking_for_order(self)
            if picking and not wizard.picking_id:
                wizard.picking_id = picking.id
                if not picking.mh_shipengine_label_id and not any(wizard.package_line_ids.mapped("mh_manual")):
                    wizard._mh_new_auto_package()
            wizard._mh_refresh_deliveries()
            action["name"] = _("MH Shipping")
        return action


class StockPickingMhShipping(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_open(self):
        action = super().action_mh_shipengine_open()
        if isinstance(action, dict):
            wizard = self.env["mh.shipengine.wizard"].browse(action.get("res_id")).exists()
            if wizard:
                wizard._mh_refresh_deliveries()
            action["name"] = _("MH Shipping")
        return action
